"""Agent #1 — Orchestrator Agent

The brain of the system. Two phases:
1. PLAN: Analyze query → classify task → decide which agents to invoke
2. SYNTHESIZE: Merge results from domain agents into final response

Uses: Gemini 2.5 Flash Lite for task classification, planning, and synthesis.
"""

from __future__ import annotations

import asyncio
import os
from pydantic import BaseModel, Field
from typing import Literal
from langchain_core.prompts import PromptTemplate, ChatPromptTemplate
from langchain_core.output_parsers import StrOutputParser

# Restored 2026-09-07: this line was dropped in ae2d3cb when the core.clients
# import was restructured, leaving FileContextData / LegalAgentState /
# SourceMetadata unbound. orchestrator_plan_node calls
# FileContextData.from_state(state) on EVERY request, so the graph raised
# NameError at the plan node and every query returned an SSE 'error' event.
from core.state import (
    LegalAgentState, AgentResult, FileContextData, SourceMetadata,
)
from core.clients import (
    get_gemini_flash, get_gemini_flash_full, get_drafting_llm,
    get_gemini_flash_planning,
)
from core.language import (
    devanagari_language, localize_prompt, requested_language, script_of,
)
from core.logger import get_logger, log_time, short_err
from core.progress import progress
from core.source_registry import (
    SourceRegistry,
    merge_source_registries,
    source_from_sci,
    source_from_hc,
    source_from_legislation,
    source_from_web,
)
from config.prompts import (
    INJECTION_GUARD_PREAMBLE, SYNTHESIS_PROMPT, SYNTHESIS_TABLE_PROMPT,
    USER_INTENT_EXTRACTION_PROMPT,
    wrap_untrusted,
    DRAFT_SYNTHESIS_PROMPT, DRAFT_CITATION_PROMPT,
)
from config.intent import LegalArtifact, UserIntent, default_intent

log = get_logger("Orchestrator")

import re

# Prompt-injection sanitizer and the tax-appellate keyword detector were
# removed on 2026-07-25. The former was dead code (no live callers) that
# duplicated the guardrail regex; the latter was a hardcoded keyword bank
# that auto-enabled cite_appendix on CIT(A)/ITAT/GST/NCLT queries and
# violated the project's no-mechanical-patterns policy. Callers that want
# the citation appendix should pass `cite_appendix=true` explicitly, or
# rely on the env-level DRAFTING_CITE_APPENDIX_DEFAULT.


# --- Internal cite-marker stripper (BUG-09) ---
# The drafting agent emits [CITE: brief description] markers as placeholders
# for case law that the citation-injection step is supposed to fill in. After
# we switched to append-only synthesis (BUG-03), unfilled markers leaked to
# the user. This stripper removes any unfilled marker before the draft is
# returned. Keep markers that look like real legal citations alone.
_INTERNAL_CITE_MARKER_RE = re.compile(
    # [CITE: anything that's not a closing bracket]
    r"\s*\[CITE:[^\]\n]*\]\s*",
    re.IGNORECASE,
)


# Table-format intent detection and the QUERY_NORMALIZE_PROMPT legacy
# pipeline that produced free-form `response_instructions: str` were removed
# in Phase 4 of the intent layer rollout. The structured user-intent
# extractor (`_extract_user_intent`) is now the single source of truth —
# downstream consumers read `state["user_intent"].wants_table` via
# `_resolve_wants_table`. See docs/intent_layer_implementation_plan.md.


def _uploaded_text(state) -> str:
    """Raw text of the files uploaded with this request, for telling the
    matter's own litigation history apart from cited authorities."""
    try:
        fc = FileContextData.from_state(state)
    except Exception:
        return ""
    if not fc or not fc.extracted_texts:
        return ""
    return (chr(10) * 2).join((e.get("text") or "") for e in fc.extracted_texts)


def _strip_internal_cite_markers(text: str) -> str:
    """Remove unfilled `[CITE: ...]` placeholder markers from the final draft.

    These are internal scaffolding emitted by the section-generation prompt
    rule #9. After synthesis, any marker that survived was never matched to
    a real citation — surfacing it to users is noise.
    """
    if not text:
        return text
    cleaned = _INTERNAL_CITE_MARKER_RE.sub(" ", text)
    # Tidy stray whitespace/punctuation introduced by the substitution
    cleaned = re.sub(r" +([.,;:!?])", r"\1", cleaned)  # " ." -> "."
    cleaned = re.sub(r"  +", " ", cleaned)              # double spaces
    cleaned = re.sub(r"\n +", "\n", cleaned)            # leading line spaces
    return cleaned.strip()


# --- Drafting Intent Detection (intent-driven, no regex) ---
# The original verb+noun regex bank is gone. Drafting intent now reads
# `UserIntent.task_intent == "draft"` populated by the always-on extractor
# (`_extract_user_intent`). The extractor handles native-language verbs,
# polite/passive phrasings, and conservative defaults (when ambiguous between
# "draft" and "explain", it picks "explain") — exactly the cases the regex
# bank could not cover without continuous keyword maintenance.


# --- argument requests are analysis, not drafting -----------------------------
# "Give me arguments in favor of the accused in a bail application under
# Section 439 CrPC" straddles the extractor's draft trigger ("give me a
# <doc>") and its own rule that "draft arguments for <party>" is analysis.
# Some runs return task_intent="draft"; two code paths then promote Drafting
# to primary and the user receives a full pleading with cause title, PRAYER
# and placeholders (advocate test, 2026-09-11). The signal that settles it
# deterministically: the request names arguments/submissions/points/grounds/
# defences/strategy, and no production verb is attached to a DOCUMENT noun.
# "Draft written arguments for the accused" and "prepare a bail application"
# stay drafting requests.
_ARGUMENT_CUE_RE = re.compile(
    r"\b(?:arguments?|counter-?arguments?|submissions?|points? (?:to|i should|i can|we can) (?:argue|submit|raise|make|press)|"
    r"talking points|grounds (?:to|i can|we can) (?:argue|urge|raise)|defen[cs]es?|"
    r"strategy|line of argument|cross-?examination|how (?:to|should i) argue|what (?:should|can) i argue|"
    r"case (?:for|against) (?:the |my )?(?:petitioner|respondent|accused|applicant|appellant|plaintiff|defendant|prosecution|defen[cs]e|client)|"
    r"points? (?:in favou?r of|against)|reasons? (?:why|for|against)|how (?:do|can|should) i (?:oppose|resist|defend|challenge))\b"
    r"|तर्क|दलील|बहस",
    re.IGNORECASE,
)
_PRODUCTION_VERB_ON_DOC_RE = re.compile(
    r"\b(?:draft|prepare|write|compose|create|generate|make|draw up|file|give me|i need)\b"
    r"(?:\s+(?:a|an|the|me|us|my|our|strong|detailed|comprehensive|complete|full|formal|proper|short))*\s+"
    r"(?:written (?:arguments?|submissions?|statement)|memorandum|memo of arguments|synopsis|"
    r"application|petition|plaint|notice|affidavit|reply|rejoinder|complaint|appeal|deed|agreement|contract|"
    r"will|mou|suit|writ|slp|bail application|anticipatory bail)\b",
    re.IGNORECASE,
)


def _is_argument_request(query: str) -> bool:
    """True when the user wants arguments, not a document. Pure."""
    if not query:
        return False
    if not _ARGUMENT_CUE_RE.search(query):
        return False
    return not _PRODUCTION_VERB_ON_DOC_RE.search(query)


def _apply_argument_override(query: str, task: str, tasks_planned: list[str], intent):
    """Correct BOTH routing signals for an argument request. Pure.

    Returns (task, tasks_planned, intent, changed). The classifier and the
    intent extractor are separate LLM calls and either can misfire alone:
    on 2026-09-11 the extractor said draft; on 2026-09-13 the extractor
    said analyze and the classifier picked Drafting as primary, so the
    intent-gated override never ran and a full bail pleading shipped.
    """
    if not _is_argument_request(query):
        return task, tasks_planned, intent, False
    changed = False
    if intent is not None and getattr(intent, "task_intent", None) == "draft":
        intent = intent.model_copy(update={"task_intent": "analyze"})
        changed = True
    if task == "Drafting":
        task = "Scenario"
        changed = True
    if "Drafting" in tasks_planned:
        tasks_planned = [a for a in tasks_planned if a != "Drafting"]
        changed = True
    if task == "Scenario" and "Scenario" not in tasks_planned:
        tasks_planned = ["Scenario"] + tasks_planned
        changed = True
    return task, tasks_planned, intent, changed


# Agents that do the research half of a research-before-draft request: the
# analysis agents plus the statute agents the planner may have chosen.
_RESEARCH_AGENTS = ("Scenario", "Legal_Concepts", "Legislation", "Newacts")


def _research_mode(intent) -> str:
    return (getattr(intent, "research_before_draft", "none") or "none") if intent is not None else "none"


def _apply_research_first_override(task: str, tasks_planned: list[str], intent):
    """Honour an explicit research-before-draft instruction. Pure.

    Returns (task, tasks_planned, intent, changed). The classifier's rule
    "production verb + document noun -> Drafting" fires on "I need to prepare
    a draft of suit ... (before drafting I want to research the legal aspect,
    how should I state the facts)" (prod 2026-10-25): the plan became
    ['Drafting'] alone, the strip removed the research agents, and a full
    plaint shipped in place of the research.

    research_only      -> Scenario primary, Drafting out of the plan, the
                          planner's research agents kept; task_intent set to
                          "analyze" so no later rule (multi-intent, drafting
                          reconciliation, draft-from-file) re-adds Drafting.
    research_and_draft -> Drafting primary, Scenario guaranteed in the plan;
                          the cite-appendix strip keeps the research agents
                          and synthesis puts the research first.
    """
    mode = _research_mode(intent)
    if mode == "research_only":
        before = (task, list(tasks_planned))
        if getattr(intent, "task_intent", None) == "draft":
            intent = intent.model_copy(update={"task_intent": "analyze"})
        if task == "Drafting":
            task = "Scenario"
        tasks_planned = [a for a in tasks_planned if a != "Drafting"]
        if task == "Scenario" and "Scenario" not in tasks_planned:
            tasks_planned = ["Scenario"] + tasks_planned
        if not tasks_planned:
            tasks_planned = [task]
        return task, tasks_planned, intent, (task, tasks_planned) != before
    if mode == "research_and_draft":
        before = (task, list(tasks_planned))
        task = "Drafting"
        rest = [a for a in tasks_planned if a not in ("Drafting", "Scenario")]
        tasks_planned = (["Drafting", "Scenario"] + rest)[:4]
        return task, tasks_planned, intent, (task, tasks_planned) != before
    return task, tasks_planned, intent, False


def _wants_drafting(intent: UserIntent | None) -> bool:
    """True iff the user wants the AI to PRODUCE a legal document.

    Reads the typed task_intent from the structured extractor. Conservative
    fallback when intent is missing or low-confidence: False (don't
    spuriously add Drafting; rely on the LLM planner).
    """
    if intent is None or intent.confidence < 0.5:
        return False
    return intent.task_intent == "draft"


# --- Task Classification (migrated from v1 task_identifer.py) ---

class IdentifyTaskSchema(BaseModel):
    task: Literal[
        "Drafting", "Judgment", "Legislation", "Constitution",
        "Scenario", "Maxim", "Newacts", "Legal_Concepts",
        "SCI_Judgment", "GST_Judgment", "Tribunal_Judgment", "Document",
        "Non_legal", "Other",
    ] = Field(..., description="The primary legal task type")


class ClassifyAndPlan(BaseModel):
    """Merged classification + planning result — single LLM call."""
    task: Literal[
        "Drafting", "Judgment", "Legislation", "Constitution",
        "Scenario", "Maxim", "Newacts", "Legal_Concepts",
        "SCI_Judgment", "GST_Judgment", "Tribunal_Judgment", "Document",
        "Non_legal", "Other",
    ] = Field(..., description="The primary legal task type")
    agents: list[str] = Field(
        ...,
        description="List of agent names to invoke (1-3): Legislation, Judgment, Newacts, Drafting, Scenario, Constitution, Maxim, Legal_Concepts, SCI_Judgment, GST_Judgment, Tribunal_Judgment, Document",
    )
    reasoning: str = Field(..., description="Brief reasoning for task type and agent selection")


def _classify_task_regex_fallback(query: str) -> str:
    """Minimal task-classification fallback when the LLM call fails.

    The 50-line keyword cascade that used to live here was retired. Any
    keyword-based routing is now derived from the typed UserIntent (read
    via `_classify_task_from_intent`). On a hard LLM failure with no
    intent available, default to Legal_Concepts — the safest catch-all,
    since its agent runs a web-search-grounded explanation that gives
    the user *something* useful regardless of topic.

    Called from orchestrator_plan_node as the ultimate fallback when
    _classify_task_from_intent returns None AND the merged classify+plan
    call has failed — Legal_Concepts is the safest catch-all since its
    agent is web-grounded and returns *something* useful on any topic.
    """
    return "Legal_Concepts"


def _classify_task_from_intent(intent: UserIntent | None) -> str | None:
    """Derive a primary task from a typed UserIntent, when available.

    Used as the failure-time mapping inside `orchestrator_plan_node`: when
    classify+plan times out or errors AND we did extract an intent, we
    project the intent's typed fields into a single task name. Returns
    None when intent is missing or no field strongly identifies a task —
    caller falls back to `_classify_task_regex_fallback`.
    """
    if intent is None or intent.confidence < 0.5:
        return None
    ti = intent.task_intent
    if ti == "chat":
        return "Non_legal"
    if ti == "ask_about_file":
        return "Document"
    if ti == "draft":
        return "Drafting"
    if ti == "analyze":
        return "Scenario"
    if intent.wants_supreme_court:
        return "SCI_Judgment"
    if intent.wants_gst_rulings:
        return "GST_Judgment"
    if intent.wants_tribunal_rulings:
        return "Tribunal_Judgment"
    if intent.wants_constitution:
        return "Constitution"
    if intent.wants_maxim:
        return "Maxim"
    if intent.include_case_law:
        return "Judgment"
    if intent.wants_statute_text:
        return "Legislation"
    return "Legal_Concepts"


# --- Multi-Agent Planning ---

class AgentPlan(BaseModel):
    agents: list[str] = Field(
        ...,
        description="List of agent names to invoke: Legislation, Judgment, Newacts, Drafting, Scenario, Constitution, Maxim, Legal_Concepts, SCI_Judgment, GST_Judgment, Tribunal_Judgment, Document",
    )
    reasoning: str = Field(..., description="Brief reasoning for agent selection")


CLASSIFY_AND_PLAN_PROMPT = INJECTION_GUARD_PREAMBLE + """You are an Indian legal query router. Output:
- `task`: the ONE primary task type (from the ordered list below)
- `agents`: 1-4 agents to invoke (see fan-out rules)
- `reasoning`: one sentence explaining the choice

## Sanity checks — apply BEFORE the numbered task rules

**A. Coherence.** Does the query express a request a human could look at and
act on? An input that contains letters but doesn't cohere into a request is
NOT a legitimate query — route to **Non_legal**. Failure modes to catch:

- Keyboard mashing: `"asdfghjkl"`, `"qwerty"`, `"xxxxxxx"`, `"aaaaaa"`.
- A stray production verb with no coherent object: `"draft ***##"`,
  `"write blah"`, `"prepare 12345"`, `"draft"` alone.
- A digit-heavy string dressed with a legal-sounding token but no request:
  `"302 ??? draft"`, `"IPC ###"`, `"section ***"`.
- Any query where you cannot articulate a one-sentence description of what
  the user is asking for.

A separate regex layer already rejects inputs with ZERO alphabetic
characters (`"8883241***##"`, `"@@@@@"`, `"12345"`) before you see them.
Your job here is the HARDER case: letters present, but no coherent request.

Coherence does NOT require full sentences. Abbreviated but recognisable
queries are coherent and must NOT be routed to Non_legal:
- `"S. 138 NI Act"` → coherent (Legislation)
- `"Art. 21"` → coherent (Constitution)
- `"IPC 302 vs BNS 103"` → coherent (Newacts)
- `"Hii"`, `"namaste"` → coherent greetings (Non_legal)

**B. Uncertainty tiebreaker.** When you are torn between two buckets, prefer
the SAFER / CHEAPER bucket. Priority (safest first):

> Non_legal  >  Legal_Concepts  >  Legislation / Newacts / Constitution
> >  Judgment / SCI_Judgment  >  Scenario  >  Drafting

Drafting is the most expensive pipeline in the system (per-section fan-out
+ Gemini Pro self-refine). Only pick Drafting when the user has *clearly
and coherently* asked for a filing-ready document to be produced. If in
doubt, do NOT pick Drafting.

## Task types — evaluate TOP-DOWN; FIRST match wins

1. **Non_legal** — greetings ("hi", "hello", "namaste"), casual chat, non-legal
   topics (weather, sports, math), bot-identity questions ("who are you",
   "what can you do"), OR unparseable input with no discernible legal or
   conversational meaning (pure digit runs, symbol strings, keyboard mashing,
   stray markdown characters like `***` / `##` / `---` with no accompanying
   words), OR incoherent input per Sanity Check A above. Do NOT read `***`,
   `##`, or bare numeric strings as drafting-template markers — Drafting
   (rule 3) still requires an actual production verb AND a document-noun
   word in a coherent request.
2. **Document** — the user attached files AND the ANSWER LIVES INSIDE the
   file (the query is answerable by reading / summarising / extracting
   from the uploaded content ALONE, with no external retrieval needed).
   Triggers:
   - "what does this say", "summarise this", "give me the gist"
   - "who is the plaintiff / accused / complainant in this document"
   - "what sections are mentioned in this FIR"  (sections listed on the file)
   - "extract the party names / dates / amounts from this"
   - "translate this document"
   - "which court is this from"
   NOT Document even when files are attached — route to the appropriate
   domain agent instead (per Gap #1 the domain agent will still see the
   file text as reference context in its system prompt):
   - "give me relevant case laws" / "cite similar judgments" → **Judgment**
     (case-law lookup — answer lives in the ES judgment index, not the file)
   - "explain Section 117 BNS" / "what does Section 138 say" → **Newacts**
     or **Legislation** (statute text lookup — answer lives in the statute
     database, not the file)
   - "draft a bail application" / "write a reply notice" → **Drafting**
     (production of a new document; file is source material, not answer)
   - "what remedies do I have" / "arguments for the accused" → **Scenario**
     (situational analysis — file is fact-context, answer requires
     external legal reasoning)
   - "does this violate the basic structure" / "which Article applies"
     → **Constitution** (Constitutional analysis)
   - "which BNS sections would apply to these facts" → **Newacts**
     (section-picking based on file facts — answer requires knowledge of
     the BNS index, not just the file)
   Decision rule: ask "if I could ONLY read the file and nothing else, could
   I answer this?" YES → Document. NO → route to the domain agent that owns
   the external knowledge needed, and trust that the file will be visible
   to that agent as reference context.
3. **Drafting** — explicit production verb (draft / write / prepare / create /
   generate / compose / draw up / redraft / "give me a" / "I need a") PLUS a
   filing-ready document noun (plaint, petition, written statement, bail
   application, affidavit, legal notice, agreement, contract, deed, MOU, will,
   divorce petition, reply, rejoinder, etc.).
   NOT Drafting:
   - The user asks to research / analyse the law or how to state the facts
     BEFORE drafting, or not to draft yet ("before drafting I want to
     research...", "first analyse the law", "don't draft yet") and does not
     ask for the document in this response → **Scenario**, even with a
     production verb and a document noun.
   - Tactical outputs (arguments, cross-examination questions, strategy,
     defences, briefs of advice) → **Scenario**, even if the user says "draft".
   - Questions ABOUT documents (format, essential elements, requirements,
     "how to file", "difference between X and Y", "what is a written
     statement") → **Legal_Concepts** or **Legislation**.
   - Production verb attached to garbage or nothing coherent: `"draft ***##"`,
     `"write asdfgh"`, `"prepare 12345"`, `"draft"` alone → **Non_legal**.
     The keyword "draft" is necessary but NOT sufficient — the document noun
     must be a real, named filing-ready document referenced in a legible
     sentence. Keyword presence without coherent context is Non_legal, not
     Drafting.
   - A lone document noun with no verb and no context (`"petition"`,
     `"affidavit"`, `"bail application"`, `"legal notice"`) → **Legal_Concepts**.
     A bare noun is almost always a question ABOUT the document type, not a
     request to produce one. If the user actually wants a draft, they will
     say so in the next turn.
   - Under-specified single-word variants that look like drafting requests
     but lack the document noun ("draft me one", "prepare something",
     "make a doc") → **Non_legal** or ask for clarification via Legal_Concepts.
4. **Newacts** — the query references any of the 6 codes: IPC, BNS, CrPC,
   BNSS, IEA, BSA (any spelling / any language / full-name variants like
   "Indian Penal Code", "Code of Criminal Procedure", "Bharatiya Nyaya
   Sanhita"). Includes section references inside them ("Section 302 IPC",
   "Section 438 BNSS", "Section 65B Evidence Act").
   HARD RULE: NEVER also add Legislation to the agents list. Newacts already
   covers both old (IPC / CrPC / IEA) and new (BNS / BNSS / BSA) statute text.
5. **Legislation** — any OTHER Indian central or state act, or a specific
   section within one: NI Act (Sec 138), Companies Act, Hindu Marriage Act,
   GST Act, Specific Relief Act, Consumer Protection Act, POCSO, JJ Act,
   IBC, Motor Vehicles Act, etc.
6. **Constitution** — an Article of the Constitution ("Article 21",
   "Article 32"), a fundamental right, a directive principle, or the Preamble.
7. **SCI_Judgment** — user explicitly names the Supreme Court ("SC",
   "Hon'ble Supreme Court", "apex court") OR names a famous SC landmark case
   (Kesavananda Bharati, Puttaswamy, Maneka Gandhi, Vishaka, Navtej, D.K. Basu,
   Arnesh Kumar, Hussainara Khatoon, etc.).
8. **GST_Judgment** — GST AAR / AAAR / advance ruling / classification appeal
   under GST / GST ITC dispute / HSN code ruling / state GST appellate order.
8A. **Tribunal_Judgment** — orders / decisions of an Indian tribunal or
   commission: TDSAT, CESTAT / CEGAT, CAT, CIC, NGT, NCDRC, APTEL, CERC,
   Company Law Board, IPAB, AAR (income tax / customs), Copyright Board —
   named, or "tribunal orders" on a topic (carriage fee disputes, CENVAT
   credit, RTI exemptions, environmental clearance). GST AAR / AAAR stays
   GST_Judgment. Requires a request for the tribunal's ORDERS / DECISIONS /
   RULINGS / what it HELD. A question ABOUT a tribunal — its jurisdiction,
   powers, composition, limitation, how to file or appeal ("What is the
   jurisdiction of the NGT?", "How do I file a complaint before TDSAT?") —
   is NOT Tribunal_Judgment: route it to Legal_Concepts (or Legislation
   when it names the statute).
9. **Judgment** — the user names a specific case OR asks for court decisions
   / precedents from High Courts or unspecified courts.
10. **Maxim** — a Latin legal maxim or doctrine (res judicata, audi alteram
    partem, estoppel, nemo judex, actus reus, mens rea, ubi jus ibi remedium,
    caveat emptor, etc.).
11. **Scenario** — the query describes a SPECIFIC FACT PATTERN (the user's
    situation, a client's situation, or a hypothetical with concrete facts)
    AND asks for arguments / defences / remedies / options / strategy.
    REQUIRES facts. If the query is abstract ("how does bail work", "when to
    hire a lawyer"), it is NOT Scenario — see #12.
12. **Legal_Concepts** — educational / procedural / definitional query with
    NO specific act, NO specific section, NO specific case, NO fact pattern.
    Patterns: "how does X work", "when should I Y", "what is Z", "difference
    between A and B", "procedure for W", "how to deal with a criminal case",
    "when to hire a lawyer", "what are my rights when arrested". This is a
    first-class target — reach for it whenever the query is educational
    rather than fact- or reference-specific.
13. **Other** — legal-adjacent but nothing above matched → route to Scenario.

## Fan-out rules

### HARD RULES (apply first, override everything else)
- If task is **Non_legal**, **Document**, or **Legal_Concepts** → agents MUST
  be `[task]` alone. No fan-out under any circumstance.
- Never pair **Newacts + Legislation** in the same agents list.
- Maximum 4 agents.

### Default
- Single agent equal to the primary task.

### Additive rules (only when the user's own words trigger them)
- Asks for case laws / precedents / citations / rulings / supporting
  judgments (verbatim): add BOTH **Judgment** AND **SCI_Judgment**. Skip
  SCI_Judgment if the user scoped to "High Court only"; skip Judgment if
  they scoped to "Supreme Court only" or named a specific SC case.
  EXCEPTION: when the task is **Tribunal_Judgment**, the orders / rulings
  asked for are the tribunal's — do NOT add Judgment or SCI_Judgment. Add
  them only if the user ALSO asks for High Court / Supreme Court judgments
  in so many words ("TDSAT orders and Supreme Court rulings on ...").
- Asks for statutory text alongside another primary: add **Legislation**
  (or **Newacts** if it's one of the 6 codes — never both).
- Invokes a fundamental right alongside another primary: add **Constitution**.
- Invokes a Latin maxim alongside another primary: add **Maxim**.
- Drafting + explicit "with case laws / citations / precedents" →
  add **Judgment** (also **SCI_Judgment** if SC scope named).

### Multi-intent (CRITICAL)
When the user's query bundles multiple distinct asks in one turn (e.g. draft
a suit + explain a scenario + cite case laws + look up a specific act), include
ALL relevant agents up to the 4-cap. Do NOT collapse to just the primary-task
agent — the classifier's job is to honour the full request, not to pick a
winner. Concrete examples:
- "Draft a bail application AND cite recent SC precedents on Section 439 CrPC"
  → [Drafting, SCI_Judgment, Newacts] (three agents, up to the cap).
- "Explain Section 138 NI Act, give a demand notice format, and case laws"
  → [Legislation, Drafting, Judgment, SCI_Judgment] (at the 4-cap).
- "Give me the writ format under Article 226 and landmark judgments"
  → [Drafting, Constitution, SCI_Judgment].

## Inputs
User query: {query}
Chat summary (optional, may be stale): {chat_summary}

Return `task`, `agents`, and one-sentence `reasoning`."""


def _classify_and_plan(query: str, chat_summary: str | None = None) -> tuple[str, list[str]]:
    """Classify query AND plan agents in a single LLM call.

    Returns (task, agents_list).
    Falls back to regex classification + single-agent plan on failure.
    """
    try:
        with log_time(log, "Classify + plan (merged)"):
            llm = get_gemini_flash(temperature=0.1).with_structured_output(
                ClassifyAndPlan, include_raw=True,
            )
            prompt = ChatPromptTemplate.from_template(CLASSIFY_AND_PLAN_PROMPT)
            chain = prompt | llm
            # Wrap untrusted inputs in spotlighting delimiters — pairs with
            # INJECTION_GUARD_PREAMBLE prepended to the prompt above. Without
            # the wrapping, the preamble references delimiters that never
            # appear in the input and is empty theater. F8 backport.
            raw_and_parsed = chain.invoke({
                "query": wrap_untrusted(query),
                "chat_summary": wrap_untrusted(chat_summary or ""),
            })
        from core.token_tracker import record as _record_tokens
        _record_tokens("Orchestrator", "classify_and_plan", raw_and_parsed.get("raw"))
        result = raw_and_parsed["parsed"]

        task = result.task
        agents = result.agents[:4]  # cap at 4 (bumped from 3 on 2026-06-30 to allow Scenario + Legislation + Judgment + SCI_Judgment fan-out)
        if not agents:
            agents = [task]

        # Telemetry cross-check (Drafting agreement) was retired with the
        # regex bank. The planner's Drafting decision is now validated
        # downstream against `extracted_intent.task_intent` in
        # `orchestrator_plan_node`.

        log.info("Classify+plan completed",
                 task=task, agents=agents,
                 source="llm",
                 reasoning=result.reasoning[:120])
        return task, agents

    except Exception as e:
        # Propagate to caller (orchestrator_plan_node) so it can apply the
        # intent-aware fallback path (`_classify_task_from_intent`). Returning
        # a Legal_Concepts-as-fallback tuple here would silently swallow
        # the LLM failure AND prevent the intent fallback from running —
        # the user's "draft a bail application" gets misrouted to a
        # web-grounded explanation.
        log.warning("Classify+plan LLM failed; propagating to caller",
                    error=str(e), source="raised")
        raise


def _select_citation_agents(
    intent: UserIntent | None,
    existing_plan: list[str] | None = None,
) -> list[str]:
    """Select which agents should produce the citation appendix for a draft.

    Reads typed UserIntent and (when available) the already-planned agents
    to make a corpus-aware choice:

    - Judgment: always included as the case-law source.
    - SCI_Judgment: when `intent.wants_supreme_court` (user named SC /
      famous SC landmark case).
    - GST_Judgment: when `intent.wants_gst_rulings`.
    - Newacts vs Legislation: if the planner LLM already chose Newacts
      for this draft (i.e. the query is about BNS/IPC, BNSS/CrPC,
      BSA/IEA), the citation appendix uses Newacts too — Legislation
      would re-fetch the same content from a less-curated index AND
      pollute the appendix with wrong-corpus hits. Otherwise default
      to Legislation.

    Previously the function unconditionally appended Legislation even
    for criminal-code queries, leaking wrong-corpus statute hits into
    the citation appendix.
    """
    existing = set(existing_plan or [])
    agents = ["Judgment"]
    if intent is not None and intent.wants_supreme_court:
        agents.append("SCI_Judgment")
    if intent is not None and intent.wants_gst_rulings:
        agents.append("GST_Judgment")
    if intent is not None and intent.wants_tribunal_rulings:
        agents.append("Tribunal_Judgment")
    # Corpus-aware statute pick. Newacts indexes BNS/IPC, BNSS/CrPC,
    # BSA/IEA; Legislation indexes everything else. Prefer Newacts when
    # the planner already routed there.
    if "Newacts" in existing:
        agents.append("Newacts")
    else:
        agents.append("Legislation")
    # Dedup while preserving order
    seen: set[str] = set()
    out: list[str] = []
    for a in agents:
        if a not in seen:
            seen.add(a)
            out.append(a)
    return out


def _detect_multi_intent(intent: UserIntent | None, task: str) -> list[str]:
    """Intent-driven multi-agent enrichment.

    Reads typed UserIntent fields populated by the extractor and surfaces
    additional agents the planner should add. Replaces the previous
    keyword-scan safety net.
    """
    if intent is None or intent.confidence < 0.5:
        return []
    # Legal_Concepts primary is STRICTLY single-agent (see the HARD RULES
    # block in CLASSIFY_AND_PLAN_PROMPT). The web-grounded legal_concepts
    # agent produces a self-contained answer; any fan-out here reintroduces
    # the concat-of-agent-outputs artifact seen in the 2026-07-23 same-thread
    # smoke ("How to deal with a criminal case?" → 4-agent plan → duplicate
    # PDF blocks + self-contradiction in turn 2). If the user genuinely
    # references a specific act / case / Article / maxim, the top-down
    # decision procedure in CLASSIFY_AND_PLAN_PROMPT will have already
    # routed to that more specific task (Newacts / SCI_Judgment / etc.)
    # before falling through to Legal_Concepts — so reaching here with
    # task == "Legal_Concepts" means the query is genuinely educational
    # and no enrichment is warranted.
    if task == "Legal_Concepts":
        return []
    extra: list[str] = []
    # A question about a tribunal's orders is answered from the tribunal
    # index. The HC and SC agents have nothing on, say, a TDSAT petition,
    # fall back to the web, and show "searching the web" while the tribunal
    # agent answers (dev, 2026-10-16). The SC agent still joins when the user
    # names the Supreme Court (wants_supreme_court, below). Keyed on the
    # primary task, not on wants_tribunal_rulings: "case laws on medical
    # negligence" also wants consumer-commission orders, and still needs the
    # HC and SC precedents.
    tribunal_scoped = task == "Tribunal_Judgment"
    if intent.include_case_law and not tribunal_scoped:
        # Fan out to BOTH High Court (Judgment) AND Supreme Court (SCI_Judgment)
        # when case law is requested, regardless of whether the user explicitly
        # named the apex court.
        #
        # Why both, not either: substantive Indian-law topics (medical
        # negligence, consumer protection, fundamental rights, family law,
        # service matters) have their landmark precedents at the Supreme
        # Court — Jacob Mathew, Indian Medical Association v V.P. Shantha,
        # Kesavananda Bharati, etc. The HC index has the regional / recent
        # case law that supplements them. The previous "SCI OR Judgment"
        # gate, keyed only on `wants_supreme_court`, silently dropped SC
        # cases whenever the user phrased the request generically ("with
        # supporting case laws"), and the HC agent's relevance gate would
        # then fall through to web search when the HC corpus didn't have
        # on-point hits — surfacing "AI-Generated" placeholders instead of
        # the real SC PDFs the SCI corpus had ready.
        #
        # The 4-agent cap downstream still bounds fan-out cost.
        if task != "Judgment":
            extra.append("Judgment")
        if task != "SCI_Judgment":
            extra.append("SCI_Judgment")
    if intent.wants_statute_text and task not in ("Legislation", "Newacts"):
        extra.append("Legislation")
    if intent.wants_constitution and task != "Constitution":
        extra.append("Constitution")
    if intent.wants_maxim and task != "Maxim":
        extra.append("Maxim")
    if intent.wants_scenario_analysis and task != "Scenario":
        extra.append("Scenario")
    if intent.wants_supreme_court and task != "SCI_Judgment" and "SCI_Judgment" not in extra:
        extra.append("SCI_Judgment")
    if intent.wants_gst_rulings and task != "GST_Judgment":
        extra.append("GST_Judgment")
    if intent.wants_tribunal_rulings and task != "Tribunal_Judgment":
        extra.append("Tribunal_Judgment")
    if intent.task_intent == "draft" and task != "Drafting":
        extra.append("Drafting")
    return extra


# --- Per-Agent Query Rewriting ---

import json as _json

AGENT_QUERY_REWRITE_PROMPT = """You are a legal query optimizer. Rewrite the user's query into specialized search queries for each assigned agent.

Each agent has a different database and purpose:
- Judgment: Searches court case law database. Query should focus on: legal topic keywords, cause of action, type of case (e.g. "medical negligence", "consumer complaint", "property dispute"). PARTY NAMES — use judgment: when the user names parties in case-citation style ("Kesavananda Bharati v. State of Kerala", "Vishaka v. State of Rajasthan", "Maneka Gandhi", "Puttaswamy") or a famous landmark case, KEEP the names in the rewritten query — those are real cases and the name is the strongest match signal. When the user names parties in factual-scenario style ("Mr. Sharma defrauded Mrs. Verma", "ABC Corp sued XYZ Ltd", or any fictional/placeholder names like "Plaintiff X", "John Doe"), STRIP them and use generic legal topic terms instead — those names won't match real case law. Apply common sense: capitalized proper nouns paired with "v." or "vs" are case citations; lowercase first names in narrative prose are factual parties.
- Legislation: Searches Indian act/statute database by full-text match. IMPORTANT: Focus on the SINGLE most relevant act and its specific sections. Do NOT list multiple acts — the search engine will match the first act name it finds. Example: "Consumer Protection Act 2019 Section 2 definition of consumer deficiency in service medical negligence" (not "Indian Contract Act; IPC; Consumer Protection Act").
- Newacts: Searches BNS/IPC, BNSS/CrPC, BSA/IEA database. Query should mention the specific criminal code sections or topics.
- Drafting: Creates legal documents. Query should specify: document type, parties, key facts, relief sought.
- Scenario: Performs web-grounded legal analysis. Query should include: full factual situation, what analysis is needed (arguments, remedies, forum).
- Constitution: Searches constitutional provisions database. Query should specify: Article numbers, fundamental rights, constitutional principles.
- Maxim: Searches legal maxims database. Query should specify: maxim name, doctrine, Latin phrase.
- Legal_Concepts: General legal explanation. Query should be the legal concept to explain.
- SCI_Judgment: Searches Supreme Court database. Query should focus on: SC-specific case names, constitutional questions, landmark rulings.
- GST_Judgment: Searches GST AAAR (Appellate Authority for Advance Ruling) order database. Query should focus on: GST issue (classification / ITC / valuation / exemption), HSN code, GST section/notification, applicant name, state. Do NOT include unrelated tax topics (income tax, customs).
- Tribunal_Judgment: Searches orders of Indian tribunals and commissions (TDSAT, CESTAT/CEGAT, CAT, CIC, NGT, NCDRC, APTEL, CERC, CLB, IPAB, AAR, Copyright Board). Query should focus on: the tribunal named (keep its name or abbreviation exactly), the issue, the statute / regulation and section, party names written as case parties. Do NOT add High Court or Supreme Court wording.

Rules:
1. Each rewritten query must be self-contained and optimized for that agent's search database.
2. Keep queries concise (under 100 words each). Scenario can be longer.
3. Extract and include specific legal terms: act names, section numbers, doctrines, party types.
4. For Legislation: pick the SINGLE most relevant act for the user's primary legal issue. Do NOT list multiple acts.
5. For Judgment: NEVER include fictional party names from the user's scenario. Use only legal topics and case type keywords.
6. Return valid JSON object mapping agent name to rewritten query.
7. LANGUAGE HANDLING — two-tier by backend. Do NOT blindly force English.

   ENGLISH-INDEXED AGENTS (Judgment, SCI_Judgment, Newacts, Legislation, GST_Judgment, Tribunal_Judgment) — translate the SURROUNDING NARRATIVE to English for retrieval efficiency, but PRESERVE VERBATIM every noun that carries retrieval signal: party names (both transliterated Latin form AND the original non-Latin form when present), section numbers, act names, dates, monetary amounts, and any explicit COUNT / SCOPE directive ("5 judgments", "top 3 cases", "landmark rulings only", "High Court only"). The rewritten query is an English sentence that CARRIES the native / original nouns, not a translation that DROPS them.
   Example — input "मुझे BNSS की धारा 480 पर 5 सुप्रीम कोर्ट के जजमेंट दो":
     SCI_Judgment: "Section 480 BNSS anticipatory bail Supreme Court cases (5 landmark judgments requested)"
     Newacts:      "Section 480 BNSS anticipatory bail"
   Example — input "श्री कैलास जगताप v. Ram Kumar case citations":
     Judgment:     "Kailas Jagtap (श्री कैलास जगताप) v. Ram Kumar case citations"

   LANGUAGE-FLEXIBLE AGENTS (Scenario, Constitution, Maxim, Legal_Concepts, Document, Drafting) — do NOT force English translation. Pass the query through in its ORIGINAL language (Hindi stays Hindi, Marathi stays Marathi). These agents run Gemini-based reasoning or Google Search grounding that handles Indian languages natively; forcing English translation loses register nuance without gaining retrieval efficiency. You may still optimise / clarify the query, but keep the OUTPUT language identical to the INPUT language.

   If the input is already in English, this rule is a no-op for both tiers.

User Query: {query}
Agents: {agents}

Return JSON object like: {{"Judgment": "...", "Legislation": "..."}}"""

# Inserted before "User Query:" only when the user attached documents and
# core.case_focus produced a focus line. Without it the search agents saw the
# question alone: an NDPS anticipatory-bail application asked "case laws based
# on the attached FIR" came back with IPC 406/420 cheating cases (prod
# 2026-11-01). No attachment: the prompt above is sent unchanged.
AGENT_QUERY_REWRITE_FILE_ADDENDUM = """ATTACHED DOCUMENTS: the user uploaded documents with this question. Their case focus (statute and sections, offence, key facts, stage, relief):
{case_focus}

8. When the question refers to the attached documents or to the user's own matter ("attached FIR", "this document", "my case", "based on the file", "on these facts"), build every search agent's query (Judgment, SCI_Judgment, Newacts, Legislation, GST_Judgment, Tribunal_Judgment, Scenario, Constitution) around the case focus: carry its statute and section numbers, the offence, the facts that decide the legal test (e.g. substance and quantity), the stage and the relief asked about. Never replace the document's statute or offence with a different one.
   - Newacts: give section numbers only for BNS/IPC, BNSS/CrPC and BSA/IEA provisions; name any other statute by its act name, without its section numbers.
   - Drafting: write its query from the user's request only; the drafter reads the documents itself.
9. When the question is about a different legal topic than the attached documents, ignore the case focus.

"""

# Agents whose search query the case focus can sharpen.
_CASE_FOCUS_AGENTS = frozenset({
    "Judgment", "SCI_Judgment", "Newacts", "Legislation", "GST_Judgment",
    "Tribunal_Judgment", "Scenario", "Constitution",
})


class AgentQueries(BaseModel):
    queries: dict[str, str] = Field(
        ..., description="Map of agent name to its optimized query"
    )


# =============================================================================
# Structured UserIntent extractor (intent layer rollout — Phase 4 final state).
# See docs/intent_layer_implementation_plan.md.
#
# Single LLM call (Gemini Flash Lite) parses the user's query + chat summary
# into a typed UserIntent + normalized English query. Always-on as of Phase 4.
# Replaces the legacy QUERY_NORMALIZE_PROMPT + free-form
# `response_instructions: str` + regex picker pipeline that was retired in
# Phase 4 — see git history for the deleted code.
# =============================================================================

class QueryAnalysisV2(BaseModel):
    """Combined output of the intent extractor — normalized query + typed intent.

    Both fields populated by a SINGLE LLM call (Gemini Flash Lite). Returning
    them together saves a round-trip vs. extracting them sequentially.
    """
    normalized_query: str = Field(
        ...,
        description="Query rewritten in clear English with proper-noun preservation. "
                    "Identical to QueryAnalysis.normalized_query — kept for migration.",
    )
    intent: UserIntent = Field(
        default_factory=default_intent,
        description="Structured user-intent object. See config.intent.UserIntent.",
    )


def _extract_user_intent(
    query: str, chat_summary: str = "",
    previous_intent: UserIntent | None = None,
) -> tuple[str, UserIntent]:
    """Extract structured user intent from query + chat history in one LLM call.

    `previous_intent` — the LAST turn's UserIntent (Level 1 of the follow-up
    simplification, docs/followup_pipeline_simplification_plan.md). When
    populated, the extractor is prompted to INHERIT format / language /
    depth / legal_artifact from it unless Turn N explicitly overrides them.
    Fixes the "Turn 2 short directive gets reclassified from scratch" bug.

    Returns:
        (normalized_query, UserIntent). On any failure returns
        (original_query, default_intent()) so callers have a safe fallback —
        an empty intent behaves identically to "no directive expressed".

    Token cost: ~200 output tokens × Gemini Flash Lite = roughly $0.0001/req.
    """
    try:
        with log_time(log, "Intent extraction (v2)"):
            # Full Flash tier, NOT Lite. Measured 2026-09-04: on
            # "Draft a legal notice ... and cite the relevant case law",
            # every Lite-tier model (2.5 and 3.5 alike) returned
            # response_format=prose 0/5, producing an explanation ABOUT the
            # notice instead of the notice. gemini-3.8-flash returns
            # `draft` 5/5. This prompt is ~6,500 tokens; the Lite tier does
            # not hold a spec that long — the same conclusion the language
            # critic reached at line ~966.
            llm = get_gemini_flash_planning(temperature=0.0).with_structured_output(
                QueryAnalysisV2, include_raw=True,
            )
            prompt = ChatPromptTemplate.from_template(USER_INTENT_EXTRACTION_PROMPT)
            chain = prompt | llm
            # Build the previous-intent hint. Compact and human-readable so
            # the LLM can reason about which fields to inherit. Empty string
            # when the previous turn had no meaningful directives.
            prev_hint = "(no previous turn — this is a fresh conversation)"
            if previous_intent is not None:
                _fmt = getattr(getattr(previous_intent, "response_format", None), "value",
                               str(getattr(previous_intent, "response_format", "")))
                _artifact = getattr(getattr(previous_intent, "legal_artifact", None), "value",
                                    str(getattr(previous_intent, "legal_artifact", "")))
                prev_hint = (
                    f"- response_format: {_fmt or 'unspecified'}\n"
                    f"- format_explicit: {getattr(previous_intent, 'format_explicit', False)}\n"
                    f"- language: {getattr(previous_intent, 'language', 'en')}\n"
                    f"- language_explicit: {getattr(previous_intent, 'language_explicit', False)}\n"
                    f"- strict_language: {getattr(previous_intent, 'strict_language', False)}\n"
                    f"- response_depth: {getattr(previous_intent, 'response_depth', 'standard')}\n"
                    f"- legal_artifact: {_artifact or 'unspecified'}\n"
                    # draft_edit_scope reads this: an edit needs a prior draft.
                    f"- task_intent: {getattr(previous_intent, 'task_intent', 'other')}"
                )
            raw_and_parsed = chain.invoke({
                # Both inputs flow into an LLM call, so they MUST be wrapped
                # with the injection-guard delimiters from Round 4. The
                # previous-intent hint is server-generated from typed state,
                # not user input, so it doesn't need wrapping.
                "query":                wrap_untrusted(query),
                "chat_summary":         wrap_untrusted(chat_summary or ""),
                "previous_intent_hint": prev_hint,
            })
        from core.token_tracker import record as _record_tokens
        _record_tokens("Orchestrator", "extract_user_intent",
                       raw_and_parsed.get("raw"))
        # `include_raw=True` returns {raw, parsed, parsing_error}. `parsed` is
        # None whenever the LLM output can't be coerced into QueryAnalysisV2
        # (invalid JSON, extra prose, Pydantic validation failure, safety-
        # filter strip, truncation). The prior code dereferenced .intent
        # unconditionally and crashed with a misleading AttributeError that
        # HID the real parsing_error LangChain captured (Break #5, see
        # tests/multilingual_test_2026_08_17/pipeline_investigation.md).
        result = raw_and_parsed.get("parsed")
        if result is None:
            raw_msg = raw_and_parsed.get("raw")
            parsing_error = raw_and_parsed.get("parsing_error")
            raw_content = str(getattr(raw_msg, "content", "") or "")
            finish_reason = (
                (getattr(raw_msg, "response_metadata", {}) or {}).get("finish_reason")
                if raw_msg is not None else None
            )
            log.warning(
                "Intent extraction returned no parsed output; using default_intent",
                parsing_error=short_err(parsing_error) if parsing_error else "none",
                raw_content_preview=raw_content[:400],
                raw_content_len=len(raw_content),
                raw_finish_reason=finish_reason,
            )
            return query, default_intent()
        log.info("User intent extracted",
                 format=result.intent.response_format.value,
                 format_explicit=result.intent.format_explicit,
                 language=result.intent.language,
                 language_explicit=result.intent.language_explicit,
                 depth=result.intent.response_depth,
                 confidence=result.intent.confidence)
        return result.normalized_query, result.intent

    except Exception as e:
        # Graceful degradation: an empty intent (confidence=0) tells downstream
        # consumers to fall back to the legacy heuristics. Never raise — the
        # extractor is a soft enhancement layer, not a hard dependency.
        log.warning("Intent extraction failed; falling back to default_intent()",
                    error=short_err(e), exc_info=True)
        return query, default_intent()


# ---------------------------------------------------------------------------
# Move 3 Phase A — DynamicPlanner (behind DYNAMIC_ORCHESTRATOR env flag)
#
# Replaces the parallel _classify_and_plan + _extract_user_intent pair with
# a SINGLE Gemini Flash call that returns a DynamicPlan (task + agents +
# reasoning + intent + normalized_query + cite_appendix_recommended +
# self-critique). Off by default; enable with DYNAMIC_ORCHESTRATOR=1.
#
# See docs/dynamic_orchestrator_plan.md for the design and
# config/prompts.py::DYNAMIC_PLANNER_PROMPT for the prompt.
# ---------------------------------------------------------------------------

def _dynamic_orchestrator_enabled() -> bool:
    """Feature flag: enable the DynamicPlanner. Off by default until validated."""
    return os.getenv("DYNAMIC_ORCHESTRATOR", "0") == "1"


def _dynamic_plan(
    query: str,
    chat_summary: str = "",
    previous_intent: UserIntent | None = None,
) -> "DynamicPlan":
    """Single-call planning: task + agents + intent + normalized_query.

    Replaces the parallel pair `_classify_and_plan` + `_extract_user_intent`
    with one Gemini Flash structured-output call. Returns a `DynamicPlan`
    (config/intent.py) that downstream code destructures into the same shape
    the legacy pair produced.

    On any failure returns `default_dynamic_plan()` so callers have a safe
    minimal-default fallback (Legal_Concepts, empty intent). Never raises —
    the planner is a soft enhancement, not a hard dependency.
    """
    from config.intent import DynamicPlan, default_dynamic_plan
    from config.prompts import DYNAMIC_PLANNER_PROMPT, wrap_untrusted

    try:
        with log_time(log, "DynamicPlanner (v3)"):
            # Use Gemini Flash for the planning call — fast + cheap. The plan
            # is metadata about routing/intent, not user-visible content, so
            # Flash's reasoning is more than enough. Full-quality Pro would
            # double the cost without changing the routing decision.
            llm = get_gemini_flash(temperature=0.0).with_structured_output(
                DynamicPlan, include_raw=True,
            )
            prompt = ChatPromptTemplate.from_template(DYNAMIC_PLANNER_PROMPT)
            chain = prompt | llm

            prev_hint = "(no previous turn — this is a fresh conversation)"
            if previous_intent is not None:
                _fmt = getattr(
                    getattr(previous_intent, "response_format", None), "value",
                    str(getattr(previous_intent, "response_format", "")),
                )
                _artifact = getattr(
                    getattr(previous_intent, "legal_artifact", None), "value",
                    str(getattr(previous_intent, "legal_artifact", "")),
                )
                prev_hint = (
                    f"- response_format: {_fmt or 'unspecified'}\n"
                    f"- format_explicit: {getattr(previous_intent, 'format_explicit', False)}\n"
                    f"- language: {getattr(previous_intent, 'language', 'en')}\n"
                    f"- language_explicit: {getattr(previous_intent, 'language_explicit', False)}\n"
                    f"- strict_language: {getattr(previous_intent, 'strict_language', False)}\n"
                    f"- response_depth: {getattr(previous_intent, 'response_depth', 'standard')}\n"
                    f"- legal_artifact: {_artifact or 'unspecified'}\n"
                    f"- task_intent: {getattr(previous_intent, 'task_intent', 'other')}"
                )
            raw_and_parsed = chain.invoke({
                "query":                wrap_untrusted(query),
                "chat_summary":         wrap_untrusted(chat_summary or ""),
                "previous_intent_hint": prev_hint,
            })

        from core.token_tracker import record as _record_tokens
        _record_tokens("Orchestrator", "dynamic_plan",
                       raw_and_parsed.get("raw"))

        plan = raw_and_parsed.get("parsed")
        if plan is None:
            raw_msg = raw_and_parsed.get("raw")
            parsing_error = raw_and_parsed.get("parsing_error")
            raw_content = str(getattr(raw_msg, "content", "") or "")
            log.warning(
                "DynamicPlanner returned no parsed output; using default plan",
                parsing_error=short_err(parsing_error) if parsing_error else "none",
                raw_content_preview=raw_content[:400],
            )
            return default_dynamic_plan()

        log.info(
            "DynamicPlanner result",
            task=plan.task,
            agents=plan.agents,
            confidence=plan.overall_confidence,
            cite_appendix=plan.cite_appendix_recommended,
            language=plan.intent.language,
            language_explicit=plan.intent.language_explicit,
            self_critique=plan.self_critique[:120],
        )
        return plan

    except Exception as e:
        from config.intent import default_dynamic_plan
        log.warning(
            "DynamicPlanner failed; using default plan",
            error=short_err(e), exc_info=True,
        )
        return default_dynamic_plan()


def _legacy_response_instructions(intent: UserIntent) -> str:
    """Project a structured UserIntent into the natural-language string that
    the SYNTHESIS prompts inject as `{response_instructions}`.

    Phase 2 status: the orchestrator's PICKER (table-vs-prose) no longer reads
    this — see `_resolve_wants_table`, which reads `intent.wants_table`
    directly. But the synthesis prompt templates (`SYNTHESIS_PROMPT`,
    `SYNTHESIS_TABLE_PROMPT`) still interpolate `{response_instructions}`
    to give the LLM a human-readable summary of the user's directives. So
    when the legacy normalizer was skipped (skip_normalize path), we still
    project the intent here so the prompt template is populated.

    Phase 4 will delete this once `{response_instructions}` is replaced with
    a structured directive block read directly from `state["user_intent"]`.

    The output vocabulary intentionally overlaps with `_TABLE_INTENT_RE` so
    that the legacy regex fallback at low confidence ALSO recognises the
    user's intent. Defense in depth during migration.
    """
    parts: list[str] = []
    if intent.format_explicit:
        if intent.response_format.value == "table":
            parts.append("table format")
        elif intent.response_format.value == "comparison_table":
            parts.append("comparison table")
        elif intent.response_format.value == "bullet_list":
            parts.append("bullet list")
        elif intent.response_format.value == "numbered_list":
            parts.append("numbered list")
        elif intent.response_format.value == "draft":
            parts.append("draft a document")
        elif intent.response_format.value == "outline":
            parts.append("outline format")
        elif intent.response_format.value == "json":
            parts.append("json output")
    if intent.language_explicit and intent.language != "en":
        parts.append(f"respond in {intent.language_display_name}")
    if intent.response_depth == "brief":
        parts.append("brief")
    elif intent.response_depth == "detailed":
        parts.append("detailed")
    if intent.include_case_law:
        parts.append("with case laws")
    if intent.additional_instructions:
        parts.append(intent.additional_instructions[:120])
    if not parts:
        return "Standard legal response with proper citations and markdown formatting."
    return ". ".join(p.strip() for p in parts) + "."


# =============================================================================
# Phase 2-4 of intent layer rollout — synthesis-side resolvers.
#
# These resolvers read state["user_intent"] which is populated by the
# orchestrator's intent extractor (always-on as of Phase 4). The legacy
# regex fallback was removed in Phase 4 — when extraction fails the
# fallback is `default_intent()`, which expresses "no preference".
# =============================================================================

_INTENT_CONFIDENCE_THRESHOLD = 0.7

# How long the plan phase waits for the intent extractor. It runs in
# parallel with classify+plan (30 s), so a longer wait only costs time when
# the extractor itself is slow. It was 10 s until 2026-12-04: live that day
# the extractor took ~10 s or more on 25 of 33 prod drafts, and every miss
# fell back to default_intent() — named Acts lost, and the draft review
# (self_refine) skipped because a confidence-0 intent has no directives.
# Kept below classify's 30 s.
_INTENT_TIMEOUT_S = float(os.getenv("INTENT_TIMEOUT_S", "25"))


def _resolve_wants_table(state: LegalAgentState) -> bool:
    """True iff the user wants a markdown table (TABLE or COMPARISON format).

    Reads `state["user_intent"]`. Below the confidence threshold OR when
    intent is missing, returns False (no special table routing) — the
    LLM still receives the typed intent via the agent prompt directives
    when present.
    """
    intent: UserIntent | None = state.get("user_intent")
    if intent is None or intent.confidence < _INTENT_CONFIDENCE_THRESHOLD:
        return False
    return intent.wants_table


def _resolve_non_english_target(state: LegalAgentState) -> bool:
    """True iff the RESOLVED response language is anything other than English.

    Used by the single-agent pass-through guard: pass-through returns the
    domain agent's text verbatim and skips the synthesis stage that applies
    `localize_prompt(...)`. When the target language is non-English that
    makes synthesis the last layer able to enforce the language, so we route
    through it instead of passing through.

    This deliberately keys off `_resolve_user_language` (langdetect result OR
    an explicit intent directive) rather than `intent.language_explicit`
    alone. A query typed in Devanagari resolves to "mr" with
    language_explicit=False — the explicit-only predicate this replaced let
    those requests pass through untouched, so any layer below that lost the
    directive (e.g. a web-search fallback re-localizing to its "en" default)
    handed the user an English answer with no backstop.
    """
    return _resolve_user_language(state) != "en"


async def _enforce_response_language(
    text: str, state: LegalAgentState, source_registry=None,
) -> str:
    """Audit a verbatim-returned response against the target language.

    Both single-agent return paths — the pass-through and the "primary-only,
    no non-redundant supporters" fast path — emit the domain agent's text
    UNCHANGED. There is no synthesis stage on those paths, so nothing
    re-applies `localize_prompt` and nothing checks the agent complied.
    For English that is fine. For a non-English target it means the last
    layer able to catch a defect never runs, and the defects are real:
    an English heading scaffold copied verbatim out of the agent's own
    format spec ("### New Provision:"), an English opening sentence with
    the rest of the answer in Marathi, a statutory reference re-ordered
    into native syntax, or Hindi wording inside a Marathi answer.

    No-ops for English targets and for empty text, so the English path pays
    nothing. Failures are swallowed — a critic error must never cost the
    user their answer.

    OFF BY DEFAULT — enable with `MULTILINGUAL_RESPONSE_AUDIT=1`. Measured
    2026-08-21 on this pipeline: the audit adds roughly 13s to a short
    Newacts answer and up to ~45s to a long Legal_Concepts one (critic
    ~1.5-15s depending on length, plus a refine pass when it finds
    violations). It also does not always land the fix — on a Hindi Newacts
    response the critic correctly raised 5 MAJOR violations but the
    refiner's rewrite came back 57% shorter and self_refine's
    destructive-shortening guard (rightly) discarded it, so the user got
    the original text after paying the latency. The primary defence is the
    directive in `core.language.localize_prompt`, which costs nothing and
    fixed the reported defects on its own; this flag exists so the audit
    can be switched on deliberately once that latency is acceptable.
    """
    if os.getenv("MULTILINGUAL_RESPONSE_AUDIT", "0") != "1":
        return text

    lang = _resolve_user_language(state)
    if lang == "en" or not text or not text.strip():
        return text

    intent = state.get("user_intent")
    try:
        from config.intent import default_intent
        base = intent if intent is not None else default_intent()
        # The critic reasons from the typed intent, so hand it the language
        # WE resolved rather than whatever the extractor guessed — the two
        # can disagree (langdetect markers vs extractor) and the resolver is
        # the authority. Confidence is raised on this local copy only so the
        # critic's skip-when-trivial gate does not drop the audit; nothing
        # else sees this object.
        audit_intent = base.model_copy(update={
            "language": lang,
            "confidence": max(getattr(base, "confidence", 0.0) or 0.0, 0.9),
        })
    except Exception as e:
        log.debug("Language audit: could not build audit intent", error=str(e)[:120])
        audit_intent = intent

    try:
        from core.clients import get_gemini_flash_full
        from core.self_refine import self_refine
        # Full Flash for THIS critic only. The shared critic runs on Flash
        # Lite (cost), and Lite reliably missed the language violations it
        # was asked to catch — measured 2026-08-21: it passed
        # "### पुरानी धारा: भारतीय दंड संहिता, 1860 की धारा 304" with zero
        # violations even though CRITIQUE_PROMPT rules (c) and (d) name
        # exactly that pattern as MAJOR. The judgment call is subtle (the
        # native Act name IS the official Hindi title; the house rule is
        # the English transliteration), and Lite does not make it inside a
        # prompt this long. Scoped to non-English responses, so the English
        # path pays nothing and the drafting critic keeps its cheap tier.
        refined, critiques = await self_refine(
            text,
            state.get("original_query", "") or state.get("query", ""),
            audit_intent,
            critic_llm=get_gemini_flash_planning(
                temperature=0.0, max_output_tokens=4096, thinking_budget=0,
            ),
            source_registry=source_registry,
        )
    except Exception as e:
        log.warning("Language audit failed; returning unrefined response",
                    error=short_err(e), lang=lang)
        return text

    if refined and refined != text:
        log.info("Response refined by language audit",
                 lang=lang, pre_len=len(text), post_len=len(refined),
                 iterations=len(critiques))
        return refined
    return text


def _resolve_user_language(state: LegalAgentState) -> str:
    """Return the ISO 639-1 language code to use for downstream localization.

    Priority:
      1. `state["user_intent"].language` when the intent extractor said the
         user EXPLICITLY named a target language and confidence is high.
         Catches the case where a Hindi-speaking user types in English script
         ("Section 131 in Hindi") — langdetect would say "en", but the intent
         extractor catches the explicit "in Hindi" directive.
      2. `state["user_intent"].language` when it disagrees with the detected
         language but ONLY within the same script — and only where the
         deterministic marker scorer in `core.language` found no evidence
         either way. Two same-script codes (hi vs mr, bn vs as) are exactly
         what langdetect cannot separate; the extractor read the whole
         sentence, so it is the better witness when nothing else is
         speaking. A client-supplied `preferred_language` is never
         second-guessed, and a cross-script disagreement (say "en" vs "mr")
         is never resolved here — that is a directive question, covered by
         case 1.
      3. `state["user_language"]` — populated by the memory agent's
         `detect_language()` (langdetect + script markers + Romanized
         heuristic). The default path.

    Between 1 and 2: a language the user named, read deterministically by
    `core.language.requested_language`. It applies whenever the extractor
    did not itself report an explicit language — in particular when the
    extractor timed out (10 s; 21 of 33 live dev drafts on 2026-12-03) and
    `default_intent()` (confidence 0) stands in for it. Before this, those
    requests fell through to case 3 and "Draft a legal notice in Marathi"
    came back in English.
    """
    detected = state.get("user_language", "en")
    intent: UserIntent | None = state.get("user_intent")
    confident = (intent is not None
                 and intent.confidence >= _INTENT_CONFIDENCE_THRESHOLD)

    if confident and intent.language_explicit:
        return intent.language

    requested = requested_language(state.get("original_query", "") or "")
    if requested:
        return requested

    if not confident:
        return detected

    if (
        state.get("user_language_source") != "client"
        and intent.language != detected
        and script_of(intent.language) == script_of(detected)
        and devanagari_language(state.get("original_query", "")) is None
    ):
        log.info("Same-script language tiebreak — trusting intent extractor",
                 detected=detected, intent_language=intent.language,
                 script=script_of(detected))
        return intent.language

    return detected


def _rewrite_queries_for_agents(query: str, agents: list[str],
                                case_focus: str = "") -> dict[str, str]:
    """Generate per-agent optimized queries using LLM.

    For single-agent plans, returns empty dict (agent uses original query).
    For multi-agent plans, rewrites the query for each agent's domain.

    Skips when the user's original query is already long enough to be
    standalone (>=500 chars). The AGENT_QUERY_REWRITE_PROMPT was designed
    to optimise SHORT user prompts for per-agent retrieval, and it
    compresses fact-rich drafting prompts (party names, dates, itemised
    Stridhan lists) into short search queries — which then propagates a
    facts-less query to drafting_node via agent_queries["Drafting"], and
    drafting falls back to template example values. Per
    feedback_preserve_user_query: never lose information from the user's
    prompt anywhere in the pipeline.

    Exception — Drafting + citation agents on a long query. When Drafting is
    co-planned with a citation agent (SCI_Judgment / Judgment / Legislation /
    Newacts / Constitution / Maxim) and the raw query is a full drafting
    template (>=500 chars, e.g. a party-labelled writ-petition scaffold), the
    unrewrote-everyone skip propagates the whole template to the citation
    agent's ReAct step too. The citation agent's LLM then treats the template
    as a "draft this" instruction and produces a SECOND full drafted
    document, which the orchestrator's Drafting-primary append-only synth
    glues under `### <AGENT> CITATIONS:` — the "double draft" the user sees.
    In this case we rewrite ONLY for the non-Drafting agents; Drafting is
    NOT emitted in the returned dict, so drafting_node's own fallback to
    state["query"] preserves the raw prompt verbatim (invariant intact).

    `case_focus` is the one-line summary of the user's attached documents
    (core.case_focus). When set, the rewriter builds the search agents'
    queries around it; when empty, the prompt is unchanged.
    """
    if len(agents) <= 1:
        return {}

    if len(query) >= 500:
        # Long drafting-scenario: rewrite ONLY for the non-Drafting agents.
        # Drafting is intentionally omitted from the target list so the
        # drafting_node falls back to state["query"] (raw, untouched).
        if "Drafting" in agents:
            citation_agents = [a for a in agents if a != "Drafting"]
            if not citation_agents:
                return {}
            log.info(
                "Per-agent query rewrite — Drafting co-planned with citation "
                "agents; rewriting citation agents only (Drafting reads raw)",
                query_chars=len(query),
                citation_agents=citation_agents,
            )
            return _run_rewrite_llm(query, citation_agents, case_focus)

        log.debug("Skipping per-agent query rewrite — query already standalone-length",
                  query_chars=len(query), agents=agents)
        return {}

    return _run_rewrite_llm(query, agents, case_focus)


def _rewrite_prompt_template(case_focus: str) -> str:
    if not case_focus:
        return AGENT_QUERY_REWRITE_PROMPT
    return AGENT_QUERY_REWRITE_PROMPT.replace(
        "User Query: {query}", AGENT_QUERY_REWRITE_FILE_ADDENDUM + "User Query: {query}", 1,
    )


def _run_rewrite_llm(query: str, agents: list[str], case_focus: str = "") -> dict[str, str]:
    """Invoke the LLM query rewriter for the given agent list.

    Returns {} on any failure — callers fall back to state["query"] in that
    case, so a rewriter failure never truncates the user's prompt.
    """
    try:
        with log_time(log, "Per-agent query rewriting"):
            llm = get_gemini_flash(temperature=0.1)
            prompt = ChatPromptTemplate.from_template(_rewrite_prompt_template(case_focus))
            chain = prompt | llm

            _vars = {
                "query": query,
                "agents": ", ".join(agents),
            }
            if case_focus:
                _vars["case_focus"] = case_focus
            response = chain.invoke(_vars)
        from core.token_tracker import record as _record_tokens
        _record_tokens("Orchestrator", "rewrite_per_agent_queries", response)

        text = response.text.strip()
        if text.startswith("```"):
            text = text.split("\n", 1)[1] if "\n" in text else text[3:]
            if text.endswith("```"):
                text = text[:-3]
            text = text.strip()

        parsed = _json.loads(text)
        agent_queries = {k: v for k, v in parsed.items() if k in agents and isinstance(v, str)}

        log.info("Per-agent queries generated",
                 agents=list(agent_queries.keys()),
                 query_lengths={k: len(v) for k, v in agent_queries.items()})
        return agent_queries

    except Exception as e:
        log.warning("Per-agent query rewriting failed, agents will use original query",
                    error=str(e))
        return {}


# --- Intent-Driven Plan Validation ---
# The keyword-table safety net (_PLAN_SIGNALS + _validate_and_enrich_plan)
# was retired. Plan validation now reads typed UserIntent fields
# (`include_case_law`, `wants_statute_text`, `wants_constitution`,
# `wants_maxim`, `wants_supreme_court`, `wants_gst_rulings`,
# `wants_scenario_analysis`) via `_detect_multi_intent`, and the Newacts
# veto over Legislation is a typed-field decision instead of a keyword
# scan. Adding a new corpus = add a field to UserIntent + a branch in
# _detect_multi_intent. No keyword maintenance.


def _validate_and_enrich_plan(
    tasks_planned: list[str],
    intent: UserIntent | None,
    log,
) -> list[str]:
    """Apply intent-driven enrichment + Newacts/Legislation veto.

    Replaces the prior keyword-scan validator. Reasons over typed
    UserIntent fields populated by `_extract_user_intent`. When intent
    is missing or low-confidence, leaves the plan as-is.
    """
    if intent is None or intent.confidence < 0.5:
        return tasks_planned

    # Newacts covers BOTH old and new criminal-code texts. When the user is
    # clearly asking about one of those codes, Legislation is redundant.
    # The extractor flags the act/code in `wants_statute_text` and the
    # planner LLM is asked to route IPC/BNS/CrPC/etc. queries to Newacts.
    # If the planner picked both, prefer Newacts and veto Legislation.
    if "Newacts" in tasks_planned and "Legislation" in tasks_planned:
        tasks_planned = [a for a in tasks_planned if a != "Legislation"]
        log.info("Plan veto: Newacts covers Legislation content",
                 plan=tasks_planned)

    # When the user named the Supreme Court / a famous landmark case, prefer
    # SCI_Judgment over general Judgment (or in addition, if both are valid).
    if intent.wants_supreme_court and "SCI_Judgment" not in tasks_planned:
        if len(tasks_planned) < 3:
            tasks_planned.append("SCI_Judgment")
            log.info("Plan enriched: wants_supreme_court → SCI_Judgment",
                     plan=tasks_planned)

    # GST routing trumps general statute lookups.
    if intent.wants_gst_rulings and "GST_Judgment" not in tasks_planned:
        if len(tasks_planned) < 3:
            tasks_planned.append("GST_Judgment")
            log.info("Plan enriched: wants_gst_rulings → GST_Judgment",
                     plan=tasks_planned)

    if intent.wants_tribunal_rulings and "Tribunal_Judgment" not in tasks_planned:
        if len(tasks_planned) < 3:
            tasks_planned.append("Tribunal_Judgment")
            log.info("Plan enriched: wants_tribunal_rulings → Tribunal_Judgment",
                     plan=tasks_planned)

    # Break #6 (pipeline_investigation.md): the extractor populates 6 wants_*
    # fields but this validator historically honoured only 2. When the LLM
    # classifier misses a required content agent AND the intent extractor
    # caught the ask, we should pull it back in. Cap at 4 total agents to
    # match the tasks_planned[:4] limit applied upstream.
    # When Drafting is the primary task, DO NOT enrich with Scenario /
    # Constitution / Maxim from wants_* flags. The Drafting agent handles
    # its own reasoning + retrieval via `_gather_relevant_context` + its
    # system prompt. Enriching would run each content agent's LLM (~10s +
    # ~5000 tokens) to produce output that the synthesis phase discards
    # (see the 2026-08-19 double-draft fix in orchestrator_synthesize_node
    # + the plan-phase strip in the cite_appendix=OFF branch). Without
    # this guard, `_validate_and_enrich_plan` runs AFTER the strip and
    # re-adds the very agents the strip just removed — burning tokens
    # for no user-visible output. Callers who want a separate analysis
    # alongside a draft should pass cite_appendix=true or issue an
    # explicit follow-up turn.
    _drafting_primary = "Drafting" in tasks_planned

    if (intent.wants_scenario_analysis and "Scenario" not in tasks_planned
            and not _drafting_primary):
        if len(tasks_planned) < 4:
            tasks_planned.append("Scenario")
            log.info("Plan enriched: wants_scenario_analysis → Scenario",
                     plan=tasks_planned)

    if (intent.wants_constitution and "Constitution" not in tasks_planned
            and not _drafting_primary):
        if len(tasks_planned) < 4:
            tasks_planned.append("Constitution")
            log.info("Plan enriched: wants_constitution → Constitution",
                     plan=tasks_planned)

    if (intent.wants_maxim and "Maxim" not in tasks_planned
            and not _drafting_primary):
        if len(tasks_planned) < 4:
            tasks_planned.append("Maxim")
            log.info("Plan enriched: wants_maxim → Maxim",
                     plan=tasks_planned)

    if _drafting_primary:
        _dropped_wants = []
        if intent.wants_scenario_analysis:
            _dropped_wants.append("scenario_analysis")
        if intent.wants_constitution:
            _dropped_wants.append("constitution")
        if intent.wants_maxim:
            _dropped_wants.append("maxim")
        if _dropped_wants:
            log.info(
                "Plan enrich: content-agent wants_* NOT routed "
                "(Drafting primary — reasoning handled by drafting agent)",
                dropped_wants=_dropped_wants,
                plan=tasks_planned,
            )

    # NOTE: wants_statute_text is deliberately not routed here. Choosing
    # between Newacts (IPC/BNS/CrPC/BNSS/IEA/BSA) and Legislation (everything
    # else) needs the `intent.named_acts` list — a follow-up refinement.

    return tasks_planned


# ---------------------------------------------------------------------------
# Review-and-Redraft citation-agent strip
#
# When the user uploaded a document AND asked to review/redraft it, the
# Drafting agent is the right place to retrieve supporting precedents — it
# already runs `_gather_relevant_context` (SC/HC/Legislation/Newacts top
# hits) against the user's ACTUAL matter. Co-planning SCI_Judgment /
# Judgment / GST_Judgment as separate agents on a topic-loose "landmark
# case laws" rewrite fires each of those agents' generation LLMs with a
# vague query; the LLM returns fully-shaped prose (sometimes a full second
# drafted application, sometimes 3 unrelated case summaries), and the
# Draft-Aware append-only synth path appends that prose verbatim under a
# `### <AGENT> CITATIONS:` header. This is the "highly hallucination"
# failure mode the client reported.
#
# The verb detection mirrors `_REVIEW_REDRAFT_VERBS_RE` in
# agents/drafting.py — keep both in sync. Long-term the check should move
# to a typed `UserIntent.document_analysis_mode` field.
# ---------------------------------------------------------------------------
_REVIEW_REDRAFT_VERBS_RE = re.compile(
    r"\b("
    r"review|redraft|revise|revised|revising|revision|"
    r"correct|corrected|correcting|"
    r"fix|fixing|"
    r"audit|auditing|"
    r"rectif|"
    r"amend|amending|amendment|"
    r"error|errors|mistake|mistakes"
    r")\b",
    re.IGNORECASE,
)

_CITATION_AGENTS_TO_STRIP_ON_REVIEW = ("SCI_Judgment", "Judgment", "GST_Judgment", "Tribunal_Judgment")

# Agents that _select_citation_agents auto-adds as the drafting appendix.
# When cite_appendix is OFF, these are the ONLY agents that should be
# stripped from a classifier-picked plan. Content agents (Legal_Concepts,
# Scenario, Maxim, Constitution, Non_legal, Document) must be preserved
# because they represent distinct user asks bundled with a drafting request.
_CITATIONS_ONLY_PREFIX = (
    "CITATIONS ONLY. The user is having a document drafted by another agent. "
    "Do NOT draft, redraft or restate any document. Return only the relevant "
    "authorities for the legal issues below: for each, the case name, citation, "
    "court and year, one sentence on the ratio, and the PDF link where available. "
    "Issues / matter: "
)

# research_and_draft scopes, appended to each side's query (see plan node).
_RESEARCH_ONLY_SCOPE = (
    "\n\n[SCOPE: RESEARCH SECTION ONLY. Another agent writes the document the user "
    "asked for and it is placed after your section. Do NOT draft, outline or restate "
    "the document. Write the legal research the user asked for: applicable law, "
    "issues, risks, missing documents, forum, and how to state the facts.]"
)
_DOCUMENT_ONLY_SCOPE = (
    "\n\n[SCOPE: DOCUMENT ONLY. The legal research and analysis the user asked for "
    "are written separately and placed before your document. Write only the "
    "document itself; no research notes, strategy, risk lists or forum analysis.]"
)

_CITATION_APPENDIX_AGENTS = frozenset({
    "Judgment", "SCI_Judgment", "GST_Judgment", "Tribunal_Judgment", "Newacts", "Legislation",
})


def _has_review_redraft_verbs(query: str) -> bool:
    """True when `query` contains any review/redraft/revise/audit verb."""
    return bool(query and _REVIEW_REDRAFT_VERBS_RE.search(query))


# --- Regenerate helper (Sagar bug #5, 2026-06-16) ---

_REFINE_PROMPT = """You are refining a previous legal AI response. The user
clicked "regenerate" — they want a POLISHED version of the previous answer,
NOT a completely different new response.

Rules:
- Preserve the previous response's STRUCTURE (section headings, table layouts,
  paragraph numbering, cause-title block, etc.) EXACTLY.
- Preserve the substantive content — every fact, citation, statute reference,
  party name, amount, date, and address stays the same.
- IMPROVE clarity, polish phrasing, fix typos, fix grammar, repair any markdown
  formatting issues (broken tables, missing blank lines between cause-title
  elements, code-fenced "vs", etc.).
- Do NOT add new information the user didn't ask for.
- Do NOT shorten or summarise the response.
- Do NOT change the language (if the previous response was in Marathi, the
  refined response stays in Marathi).
- Do NOT prefix with "Here is the refined version" or any other preamble.
  Start directly with the substantive content.

Original user query:
{query}

Previous response (this is what you are refining):
{previous_response}

Refined response (same structure, same content, polished phrasing):"""


async def _refine_existing_response(
    query: str,
    previous_response: str,
    user_language: str = "en",
) -> tuple[str, int]:
    """Refinement pass over a previous AI response.

    Used by the regenerate short-circuit in orchestrator_plan_node when the
    request carries `regenerate_of`. Single Gemini Flash call with low
    temperature so the refined response stays close to the original
    structure but gets a quality pass.

    Returns (refined_text, tokens_consumed).
    """
    progress("orchestrator", "Refining previous response...", step="regenerate")
    with log_time(log, "Refine previous response"):
        # Use temperature=0 so the refinement is as deterministic as possible.
        # Same input + same prompt → essentially same output, matching the
        # user's "regeneration should align with previous output" expectation.
        llm = get_gemini_flash_full(temperature=0.0, max_output_tokens=12288)
        prompt = ChatPromptTemplate.from_template(
            localize_prompt(_REFINE_PROMPT, user_language)
        )
        chain = prompt | llm
        from core.streaming import stream_chain_response
        response = await stream_chain_response(
            chain,
            {"query": query, "previous_response": previous_response},
            timeout=180,
        )
    refined = response.text
    from core.token_tracker import record as _record_tokens
    tokens = _record_tokens("Orchestrator", "refine", response)
    return refined, tokens


# --- Agent Nodes ---

async def orchestrator_plan_node(state: LegalAgentState) -> dict:
    """Phase 1 — Classify task and create execution plan.

    Steps:
    0. Normalize query (translate to English + extract user expectations)
    1. Classify query into task type
    2. Handle Non_legal rejection
    3. Plan which agents to invoke (single or multi-agent)
    4. Rewrite query per-agent for multi-agent plans
    5. Return task + tasks_planned + agent_queries + response_instructions
    """
    query = state.get("query", state["original_query"])

    # Sagar bug #5 (2026-06-16): regenerate short-circuit. When the frontend
    # passes `regenerate_of`, the user clicked "regenerate" — they want a
    # polished version of the previous response, NOT a completely different
    # new answer. Run ONE Gemini Flash refinement call here and skip the
    # full agent pipeline.
    regenerate_of = state.get("regenerate_of") or ""
    if regenerate_of.strip():
        refined, refine_tokens = await _refine_existing_response(
            query=query,
            previous_response=regenerate_of,
            user_language=state.get("user_language", "en"),
        )
        # Stream the refined content to any active SSE writer so the UX
        # matches a normal generation. Route through the URL scrubber so
        # any external link in the refined text doesn't flash into the
        # stream before guardrail_output_node strips it from final_response.
        try:
            from langgraph.config import get_stream_writer
            from core.url_filter import StreamingUrlFilter
            writer = get_stream_writer()
            url_filter = StreamingUrlFilter()
            _chunk = 40
            for i in range(0, len(refined), _chunk):
                safe = url_filter.push(refined[i:i + _chunk])
                if safe:
                    writer({"type": "token", "content": safe})
            tail = url_filter.flush()
            if tail:
                writer({"type": "token", "content": tail})
        except RuntimeError:
            pass  # batch endpoint
        log.info("Regenerate short-circuit: refined previous response",
                 prev_len=len(regenerate_of), refined_len=len(refined),
                 tokens=refine_tokens)
        # Build a synthetic agent result so downstream nodes (guardrail
        # output, source handling, etc.) see a normal-looking payload.
        from core.state import AgentResult
        refine_result = AgentResult(
            agent_name="Refiner",
            content=refined,
            sources=[],
            tokens_consumed=refine_tokens,
        )
        return {
            "task": "Refine",
            "tasks_planned": ["Refine"],
            "agent_queries": {},
            "response_instructions": "",
            "agent_results": {"Refiner": refine_result},
            "final_response": refined,
            "tokens_consumed": refine_tokens,
        }

    _original_query = state.get("original_query", query)
    summary = state.get("summary_text", "")
    user_language = state.get("user_language", "en")
    log.info("Plan phase started", query=query[:100],
             has_summary=bool(summary), query_len=len(query))

    progress("orchestrator", "Understanding your question...", step="classify")

    # --- Fast pre-checks (no LLM calls, uses original query) ---
    _GREETING_PREFIXES = (
        "hello", "hey", "hii", "helo", "hola", "namaste", "namaskar",
        "good morning", "good afternoon", "good evening", "good night",
        "how are you", "how r u", "what's up", "whats up",
        "who are you", "what are you", "how's it going", "hows it going",
    )
    _GREETING_EXACT = ("hi", "sup")
    _orig_stripped = _original_query.lower().strip().rstrip("!?,.")
    is_greeting = (
        _orig_stripped in _GREETING_PREFIXES
        or _orig_stripped in _GREETING_EXACT
        or any(_orig_stripped.startswith(g + " ") for g in _GREETING_PREFIXES)
        or any(_orig_stripped.startswith(g + " ") and len(_orig_stripped) < 30 for g in _GREETING_EXACT)
    )

    _orig_lower = _original_query.lower()

    fc = FileContextData.from_state(state)

    # Case focus of the attached documents, for the per-agent search queries
    # (Step 4). Started now so it runs alongside classification.
    _case_focus_task = None
    if (fc and fc.has_content and not is_greeting
            and not state.get("conversational_followup")):
        from core.case_focus import extract_case_focus
        _case_focus_task = asyncio.create_task(asyncio.to_thread(extract_case_focus, fc))

    # Intent extractor result (Phase 1, telemetry-only). Stays None on the
    # short-circuit paths (greeting / skip-normalize) and on extractor
    # failures. Populated only inside the parallel-gather path below when
    # INTENT_EXTRACTOR_V2 is on.
    extracted_intent: UserIntent | None = None

    # The SCI keyword pre-check (removed 2026-07-26) substring-matched
    # "supreme court judgment" anywhere in the query and hardcoded
    # tasks_planned=["SCI_Judgment"], collapsing multi-task case-pack prompts
    # ("draft FIR + charge sheet + cite Supreme Court judgments") to one
    # agent. Rule 7 of CLASSIFY_AND_PLAN_PROMPT already routes pure SCI
    # lookups correctly; the ~2s latency saving was not worth the collapse.
    # Audit 2026-09-15: the greeting short-circuit skipped the assignment at
    # the DynamicPlanner branch, so 'hi' / 'hello' raised UnboundLocalError
    # at the `if dynamic_plan is not None` tail (present since 6ece09a).
    dynamic_plan = None
    # --- Short-circuit: greeting resolved ---
    # Cost audit 2026-10-08: acknowledgements ("thank you", "ok") were
    # already forced to Non_legal AFTER classification and intent extraction
    # had run, so every one paid the two planner calls (about $0.007, 93% of
    # the request). Take the greeting short-circuit for them too.
    if is_greeting or state.get("conversational_followup"):
        log.info("Greeting / acknowledgement detected, short-circuiting classification",
                 original=_original_query[:60],
                 conversational_followup=bool(state.get("conversational_followup")))
        task = "Non_legal"
        tasks_planned = ["Non_legal"]
        response_instructions = ""

        # Override to Document if files attached
        if fc and fc.has_content:
            log.info("Non-legal overridden to Document due to file context")
            task = "Document"
            tasks_planned = ["Document"]

    else:
        # --- Change 3: Skip normalization for English queries ---
        _FORMAT_KEYWORDS = (
            "table format", "bullet", "in hindi", "in marathi", "in tamil",
            "in telugu", "in bengali", "in kannada", "in malayalam",
            "in gujarati", "in punjabi", "in urdu", "in odia",
            "hindi mein", "hindi me", "batao", "samjhao", "kaise",
        )
        # Skip query normalization when:
        #   - SHORT English query (< 500 chars) with no format keyword —
        #     nothing to normalize, original behaviour.
        #   - LONG English query (>= 1500 chars) — already standalone
        #     prose; the intent extractor's `normalized_query` field
        #     compresses fact-rich drafting prompts (party names, dates,
        #     amounts, itemised lists) into a shorter "clean English"
        #     summary, and the line below (`query = normalized_query`)
        #     then propagates that loss-y summary to every downstream
        #     agent. Per feedback_preserve_user_query: never lose
        #     information from the user's prompt anywhere in the pipeline.
        # Mid-length (500-1499) still normalizes as before — that range
        # is mostly conversational queries where normalization helps
        # retrieval without dropping facts.
        skip_normalize = (
            user_language == "en"
            and not any(k in _orig_lower for k in _FORMAT_KEYWORDS)
            and (len(query) < 500 or len(query) >= 1500)
        )

        if skip_normalize:
            log.info("Skipping normalization (English, short query)")
            response_instructions = ""
            normalized_query = query
        else:
            normalized_query = None  # will be set by parallel normalization

        # --- Change 2: Parallelize normalization + classify-plan ---
        # Build classify query with file hint.
        #
        # Historical assertion "This query is about the uploaded document(s)"
        # over-collapsed routing to Document-only whenever files were
        # attached — even when the query was a pure domain question
        # (2026-09-02: "give me case law on chain snatching" with an FIR
        # attached routed to Document, which then refused because the FIR
        # obviously didn't contain SC/HC case law). Neutralise the hint:
        # tell the classifier the FILES EXIST but let the query's actual
        # intent drive routing. Gap #1 ships the file-content-into-every-
        # agent wiring, so a domain agent that runs alongside Document
        # still sees the attached file in its system prompt.
        classify_query = query
        if fc and fc.has_content:
            # Gap #3: include per-file classifier verdicts in the hint so
            # the classifier LLM has typed signal (kind=fir, kind=judgment,
            # etc.) alongside the raw filenames. Files without a known
            # kind render as bare "<name>".
            _fk_list = getattr(fc, "file_kinds", None) or []
            _fk_by_name = {e.get("name", ""): (e.get("kind") or "") for e in _fk_list}
            _labeled = [
                f"{n} ({_fk_by_name[n]})" if _fk_by_name.get(n) and _fk_by_name[n] not in ("", "other")
                else n
                for n in fc.file_names
            ]
            file_hint = (
                f" [Files attached: {', '.join(_labeled)}. Apply "
                "rule #2's decision rule: if the answer lives INSIDE the "
                "file, route to Document. If the answer requires external "
                "retrieval (case law, statute text, drafting, scenario "
                "analysis), route to the domain agent — the file is "
                "visible to it as reference context. When a file's "
                "classified kind is shown in parentheses (e.g. 'evidence.pdf "
                "(fir)'), use it to bias routing: fir/court_order/pleading "
                "-> typically Newacts or Judgment for external context; "
                "contract -> Legislation or Scenario; notice -> Legislation "
                "or Scenario; statute -> Newacts or Legislation.]"
            )
            classify_query = query + file_hint
            log.info("File context hint added for classification", file_names=fc.file_names)

        # Phase 4: structured intent extractor is the canonical path. The
        # legacy _analyze_and_normalize_query and the regex-based
        # _wants_table_format are gone. The extractor produces both the
        # normalized query and the typed UserIntent in one LLM call.
        #
        # Feed the user's ORIGINAL message (pre-rewrite) so explicit
        # directives like "In marathi" survive. The memory node's
        # follow-up rewriter expands short messages into standalone
        # retrieval queries using chat history, which strips
        # user-facing directives (language / format / depth) that
        # aren't legal anchors. Reading directives from the raw input
        # keeps `intent.language_explicit` correct on follow-up turns.
        # Level 1 previous-intent inheritance (see
        # docs/followup_pipeline_simplification_plan.md). When the memory
        # node loaded a previous turn's typed intent from SQLite, pass it
        # in so short Turn-N directives ("in Marathi") inherit the prior
        # legal_artifact / task shape instead of reclassifying from scratch.
        _previous_intent = state.get("previous_intent")

        # Move 3 Phase A — DynamicPlanner branch. When DYNAMIC_ORCHESTRATOR=1,
        # replace the parallel _classify_and_plan + _extract_user_intent pair
        # with ONE Gemini Flash call that returns a DynamicPlan (task +
        # agents + intent + normalized_query + cite_appendix + self-critique).
        # Off by default until validated. Fallback: default_dynamic_plan()
        # on any failure, then the rest of the node proceeds normally.
        dynamic_plan = None
        if _dynamic_orchestrator_enabled():
            log.info("Plan phase: using DynamicPlanner (Move 3 Phase A)")
            try:
                dynamic_plan = await asyncio.wait_for(
                    asyncio.to_thread(
                        _dynamic_plan, _original_query, summary or "",
                        _previous_intent,
                    ),
                    timeout=30,
                )
            except asyncio.TimeoutError:
                from config.intent import default_dynamic_plan
                log.warning("DynamicPlanner timed out; using default plan")
                dynamic_plan = default_dynamic_plan()
            # Adapt the DynamicPlan into the same variables the legacy
            # dual-call path produces below. Downstream code (rest of this
            # function + return dict) reads task/agents_planned/
            # extracted_intent/response_instructions and doesn't care where
            # they came from. `dynamic_plan` is exported via the return dict
            # (LangGraph merges declared state keys) rather than mutated
            # in-place (Bug 2 fix, 2026-09-09).
            results = [
                (dynamic_plan.normalized_query, dynamic_plan.intent),
                (dynamic_plan.task, list(dynamic_plan.agents)),
            ]
        else:
            intent_coro = asyncio.wait_for(
                asyncio.to_thread(
                    _extract_user_intent, _original_query, summary or "",
                    _previous_intent,
                ),
                timeout=_INTENT_TIMEOUT_S,
            )
            classify_coro = asyncio.wait_for(
                asyncio.to_thread(
                    _classify_and_plan, classify_query,
                    chat_summary=summary if summary else None,
                ),
                timeout=30,
            )
            results = await asyncio.gather(
                intent_coro, classify_coro, return_exceptions=True,
            )

        # Process intent result first — it gives us normalized_query +
        # typed UserIntent + the natural-language projection injected into
        # SYNTHESIS_PROMPT as {response_instructions}.
        if isinstance(results[0], Exception):
            log.warning("Intent extraction failed; using default_intent",
                        error=str(results[0])[:200])
            extracted_intent = default_intent()
            response_instructions = ""
            normalized_query = query
        else:
            normalized_query, extracted_intent = results[0]
            # Only adopt the extractor's normalized form when no upstream
            # step (memory rewrite, abbreviation expansion) already
            # changed `query`. The rewriter's expanded form is a better
            # retrieval target than re-normalizing the raw 2-word
            # follow-up that the extractor just received.
            if (
                normalized_query
                and normalized_query != query
                and _original_query == query
                and not skip_normalize
            ):
                log.info("Query normalized",
                         original=query[:80], normalized=normalized_query[:80])
                query = normalized_query
            response_instructions = _legacy_response_instructions(extracted_intent)

        # Process classify+plan result
        if isinstance(results[1], Exception):
            # LLM-failure fallback: derive task from the typed intent when
            # available; otherwise the safest catch-all (Legal_Concepts).
            task = (
                _classify_task_from_intent(extracted_intent)
                or _classify_task_regex_fallback(classify_query)
            )
            tasks_planned = [task]
            log.warning("Classify+plan failed/timed out, using intent fallback",
                        error=str(results[1])[:200], task=task,
                        source="intent" if extracted_intent and extracted_intent.confidence >= 0.5 else "default")
        else:
            task, tasks_planned = results[1]
            # NOTE: Drafting false-positive strip lives downstream — after
            # _detect_multi_intent runs — so both the LLM-added and
            # safety-net-added Drafting cases are caught in one spot.

        # PR 3c: preserve prior task on short directive follow-ups after
        # Drafting (docs/followup_pipeline_simplification_plan.md Level 1).
        # When Turn N is a short directive ("in Marathi", "add a prayer
        # clause") on a prior Drafting turn, the classifier — seeing 12
        # chars of raw user query — sometimes reclassifies to Legal_Concepts
        # or Non_legal, dropping Drafting from the plan. That causes the
        # drafting fast-path to never fire and the follow-up to produce
        # a chatty answer instead of a modified draft. Force Drafting back
        # into the plan when the specific "short-directive-on-prior-draft"
        # pattern holds AND the classifier didn't already include Drafting.
        # An acknowledgement with no new ask is answered in one line by the
        # Non_legal agent, in context of the previous turn. It must never
        # inherit the prior Drafting task or be pushed to Document because
        # a file is attached. Set by the memory node; see core.followup.
        if state.get("conversational_followup"):
            log.info("Conversational follow-up - routing to Non_legal",
                     classifier_task=task, query=_original_query[:40])
            task = "Non_legal"
            tasks_planned = ["Non_legal"]
        _prev_task_state = state.get("previous_task", "") or ""
        _prev_kind_state = state.get("previous_artifact_kind", "") or ""
        if (
            not state.get("conversational_followup")
            and _prev_task_state == "Drafting"
            and _prev_kind_state == "draft"
            and _original_query
            and len(_original_query) < 200
            and "Drafting" not in tasks_planned
        ):
            from agents.drafting import _DIRECTIVE_VERBS_RE as _DRAFTING_DIRECTIVE_RE
            if _DRAFTING_DIRECTIVE_RE.search(_original_query):
                log.info(
                    "Preserving Drafting task on short directive follow-up",
                    prior_task=_prev_task_state,
                    classifier_task=task,
                    classifier_tasks_planned=tasks_planned,
                    directive_preview=_original_query[:80],
                )
                # Prefer Drafting as the primary; keep any other classifier
                # picks around in tasks_planned so multi-intent behaviour
                # (e.g. "shorten and also find cases on X") isn't lost.
                task = "Drafting"
                if "Drafting" not in tasks_planned:
                    tasks_planned = ["Drafting"] + [t for t in tasks_planned
                                                    if t != "Drafting"]

        # Handle non-legal with file context
        if task == "Non_legal" and fc and fc.has_content and not state.get("conversational_followup"):
            log.info("Non-legal overridden to Document due to file context")
            task = "Document"
            tasks_planned = ["Document"]

    # For Document task with file context, ensure Document agent is primary
    if task == "Document" and fc and fc.has_content and tasks_planned != ["Document"]:
        tasks_planned = ["Document"]
        log.info("Document task with file context — using Document agent directly",
                 file_names=fc.file_names)

    # File context: ensure Document agent is in plan if files attached.
    # Not for an acknowledgement ("ok", "thanks") on a thread whose files
    # were restored from history: audit 2026-09-11 traced "ok" after a draft
    # with a PDF to a Document call, a rewrite and a full synthesis.
    if (fc and fc.has_content and "Document" not in tasks_planned
            and task != "Non_legal" and not state.get("conversational_followup")):
        tasks_planned.append("Document")
        log.info("Document agent added for file context (multi-intent support)",
                 file_names=fc.file_names)

    # Draft + file detection: if user wants to DRAFT from an uploaded document,
    # route through Drafting pipeline (not just Document Q&A).
    # Reads typed UserIntent.task_intent="draft" (handles native-language
    # verbs, polite phrasings, conservative defaults) instead of regex.
    if fc and fc.has_content and _wants_drafting(extracted_intent):
        if "Drafting" not in tasks_planned:
            tasks_planned.insert(0, "Drafting")
            log.info("Draft-from-file detected — adding Drafting agent",
                     file_names=fc.file_names, plan=tasks_planned)

    progress("orchestrator", f"Identified: {', '.join(tasks_planned)}", substep=True, detail=task, step="classify")

    # Multi-intent enrichment driven by typed UserIntent. Replaces the
    # keyword-scan safety net. When the extractor is confident, the
    # plan reflects exactly what the user asked for; when confidence
    # is low, nothing is added (we trust the planner LLM).
    # An argument request is analysis whatever the extractor said. Override
    # BEFORE any consumer (multi-intent, reconciliation, draft-from-file)
    # reads task_intent. See _is_argument_request.
    _prev = (task, list(tasks_planned))
    task, tasks_planned, extracted_intent, _arg_changed = _apply_argument_override(
        _original_query, task, tasks_planned, extracted_intent,
    )
    if _arg_changed:
        log.warning("Argument request: routing corrected away from Drafting",
                    query=_original_query[:80], before=_prev, after=(task, tasks_planned))
    # Explicit research-before-draft instruction outranks the classifier's
    # production-verb + document-noun rule. Same position as the argument
    # override: before every consumer that can re-add Drafting.
    _prev = (task, list(tasks_planned))
    task, tasks_planned, extracted_intent, _rbd_changed = _apply_research_first_override(
        task, tasks_planned, extracted_intent,
    )
    if _rbd_changed:
        log.info("Research-before-draft: routing adjusted",
                 mode=_research_mode(extracted_intent),
                 before=_prev, after=(task, tasks_planned))
    if task not in ("Non_legal", "Document"):
        extra = _detect_multi_intent(extracted_intent, task)
        for agent in extra:
            if agent not in tasks_planned:
                tasks_planned.append(agent)
        if extra:
            log.info("Multi-intent enrichment via UserIntent",
                     extra=extra, all_agents=tasks_planned)

    task, tasks_planned, _hc_changed = _prefer_high_court_agent_for_hc_citation(
        _original_query, task, tasks_planned)
    if _hc_changed:
        log.info("High Court reporter citation: Supreme Court agent dropped from plan",
                 query=_original_query[:80], task=task, agents=tasks_planned)
    task, tasks_planned, _sc_added = _add_supreme_court_agent_for_named_case(
        _original_query, task, tasks_planned)
    if _sc_added:
        log.info("Named case without a court: Supreme Court agent added to plan",
                 query=_original_query[:80], task=task, agents=tasks_planned)

    # Drafting reconciliation (post multi-intent): when Drafting appears in
    # the plan but wasn't the primary task, the typed UserIntent from the
    # extractor is the authoritative signal on whether the user actually
    # wants a draft. Two branches:
    #  (a) `_wants_drafting(intent)` True — the intent extractor confidently
    #      says task_intent="draft". The initial classifier misclassified
    #      (e.g. as Scenario). Promote Drafting to primary and let the
    #      dedicated Drafting pipeline (ES reference lookup + Gemini 2.5 Pro
    #      + self_refine) run instead of the multi-agent fan-out. This
    #      restores the previously-broken flow where a "draft a plaint for
    #      partition" request routed to Scenario+Legislation+Judgment and
    #      never touched the Drafting agent.
    #  (b) `_wants_drafting(intent)` False — Drafting arrived from the LLM
    #      planner without intent-extractor backing (classifier
    #      hallucination). Strip it so the cite-appendix-OFF branch below
    #      doesn't silently drop the true primary agents.
    if task != "Drafting" and "Drafting" in tasks_planned:
        if _wants_drafting(extracted_intent):
            log.info("Drafting promoted to primary via typed intent",
                     prior_task=task, agents=tasks_planned)
            task = "Drafting"
            tasks_planned = ["Drafting"] + [a for a in tasks_planned if a != "Drafting"]
        else:
            tasks_planned = [a for a in tasks_planned if a != "Drafting"]
            if not tasks_planned:
                tasks_planned = [task]
            log.info("Drafting stripped (post multi-intent) — typed intent does not confirm draft",
                     task=task, agents=tasks_planned)

    # Drafting citation agents
    # Phase 1: gated behind cite_appendix flag (per-request) + env default.
    # Default OFF — citations doubled response length and ~50% of token spend
    # without making the draft itself more file-ready. Callers that want the
    # appendix pass `cite_appendix=true`.
    has_drafting = task == "Drafting" or "Drafting" in tasks_planned
    if has_drafting:
        if "Drafting" not in tasks_planned:
            tasks_planned.insert(0, "Drafting")
        from core.settings import DRAFTING_CITE_APPENDIX_DEFAULT
        _flag = state.get("cite_appendix")
        cite_appendix_on = _flag if _flag is not None else DRAFTING_CITE_APPENDIX_DEFAULT
        # The server-side tax-appellate keyword auto-enable was removed
        # 2026-07-25. Callers must pass cite_appendix=true when they want
        # citation fanout on CIT(A)/ITAT/GST/NCLT written submissions.
        # Client feedback 2026-06-19: legal notices need NO judgments and
        # office applications (RTI / department / employer / bank / etc.)
        # need NO judgments. These are correspondence, not pleadings. If
        # the intent extractor identified the request as one of these,
        # FORCE the citation appendix OFF even when the caller passed
        # cite_appendix=true. The drafting agent's stance + section prompt
        # is the second layer of defence (it strips case-law from the body).
        _non_pleading_artifacts = {
            LegalArtifact.LEGAL_NOTICE_DRAFT,
            LegalArtifact.OFFICE_APPLICATION,
        }
        _non_pleading_draft = (
            extracted_intent is not None
            and extracted_intent.legal_artifact in _non_pleading_artifacts
        )
        if cite_appendix_on and _non_pleading_draft:
            cite_appendix_on = False
            log.info(
                "cite_appendix force-disabled — non-pleading draft (notice / "
                "office application); judgments / statute appendix would be "
                "noise on a correspondence-style document",
                artifact=extracted_intent.legal_artifact.value,
            )
        if cite_appendix_on:
            citation_agents = _select_citation_agents(extracted_intent, tasks_planned)
            for ca in citation_agents:
                if ca not in tasks_planned:
                    tasks_planned.append(ca)
            tasks_planned = tasks_planned[:4]
            log.info("Drafting citation appendix enabled",
                     citation_agents=citation_agents,
                     source="request" if _flag is not None else "env_default")
        else:
            # Strip BOTH:
            #   (1) citation-appendix agents (opt-in via cite_appendix=true);
            #   (2) long-form content agents (Scenario, Constitution, Maxim,
            #       Legal_Concepts) — the Drafting agent handles its own
            #       reasoning + retrieval via `_gather_relevant_context` and
            #       its system prompt, so a co-planned content agent burns
            #       ~10s + ~5000 tokens producing output that the synthesis
            #       phase now discards anyway (see the 2026-08-19 double-
            #       draft fix in orchestrator_synthesize_node).
            #
            # Document IS preserved — it's how uploaded-file text reaches
            # the pipeline when the user attached PDFs / images.
            #
            # 2026-08-17 (commit 3ce6f0c) removed the older
            # `[Drafting|Document][:3]` filter to preserve "multi-intent
            # asks bundled inside drafting requests." In practice the
            # UserIntent extractor over-triggered `wants_scenario_analysis`
            # / `wants_constitution` on plain drafting phrasing ("draft X
            # incorporating detailed legal reasoning"), planning content
            # agents that produced redundant full drafts. The safer default
            # is: for a drafting query, the draft IS the response — extras
            # go through cite_appendix=true or an explicit follow-up turn.
            _CONTENT_AGENTS_REDUNDANT_WITH_DRAFTING = frozenset({
                "Scenario", "Constitution", "Maxim", "Legal_Concepts",
            })
            _strip_set = _CITATION_APPENDIX_AGENTS | _CONTENT_AGENTS_REDUNDANT_WITH_DRAFTING
            if _research_mode(extracted_intent) == "research_and_draft":
                # The user asked for the research as its own output: those
                # agents are the first half of the response, not redundant.
                _strip_set = _strip_set - set(_RESEARCH_AGENTS)
            _kept = [t for t in tasks_planned if t not in _strip_set]
            _stripped = [t for t in tasks_planned if t in _strip_set]
            tasks_planned = _kept[:4]
            log.info(
                "Drafting: stripped citation-appendix + redundant content agents",
                kept=tasks_planned, stripped=_stripped,
                source="request" if _flag is not None else "env_default",
            )
    else:
        # Bumped from [:3] to [:4] on 2026-06-30 so multi-intent enrichment
        # can fan out to BOTH SCI_Judgment AND Judgment alongside the
        # primary task (e.g. Scenario+Legislation+Judgment+SCI_Judgment for
        # an "arguments with case laws" prompt). The previous 3-cap silently
        # dropped SCI_Judgment whenever 4 agents were planned, which is why
        # generic case-law requests on substantive Indian-law topics never
        # surfaced real Supreme Court precedents from the SCI corpus.
        tasks_planned = tasks_planned[:4]

    # Intent-driven plan validation (Newacts/Legislation veto + SCI/GST enrich)
    tasks_planned = _validate_and_enrich_plan(
        tasks_planned, extracted_intent, log,
    )
    # Audit 2026-09-15: the Newacts veto can remove the primary agent; a task
    # whose agent never runs falls to the anchor-less generic synthesis.
    if task == "Legislation" and "Legislation" not in tasks_planned and "Newacts" in tasks_planned:
        log.info("Plan veto removed the Legislation primary; task moved to Newacts")
        task = "Newacts"

    # Review-and-Redraft with upload: strip citation agents.
    #
    # When the user uploaded a document AND asked to review/redraft it, the
    # Drafting agent is authoritative for both the corrected draft AND the
    # supporting precedents (via `_gather_relevant_context` — SC/HC/Legis/
    # Newacts top hits retrieved against the user's actual matter). Keeping
    # SCI_Judgment / Judgment / GST_Judgment co-planned on a topic-loose
    # "landmark case laws" rewrite fires each of those agents' generation
    # LLMs with a vague query, and the Draft-Aware append-only synth path
    # (orchestrator_synthesize_node) then appends their prose verbatim
    # under `### <AGENT> CITATIONS:` — the exact "highly hallucination"
    # failure mode the client reported on 2026-07-26 (Section 290 BNSS
    # plea-bargaining smoke).
    if (
        fc and fc.has_content
        and "Drafting" in tasks_planned
        and _has_review_redraft_verbs(_original_query)
    ):
        _stripped = [
            a for a in tasks_planned
            if a not in _CITATION_AGENTS_TO_STRIP_ON_REVIEW
        ]
        _removed = [a for a in tasks_planned if a in _CITATION_AGENTS_TO_STRIP_ON_REVIEW]
        if _removed:
            log.info(
                "Review-and-redraft with upload: citation agents stripped "
                "(Drafting retrieves precedents via _gather_relevant_context)",
                removed=_removed, kept=_stripped,
            )
            tasks_planned = _stripped

    # Questions about the conversation itself ("what was the cheque number
    # again?", "summarise the matter for my client") are answered from the
    # thread by the Conversation agent, with no legal search. The memory
    # node's rewriter labels them `recall` (it sees the chat and the case
    # sheet; the classifier sees only the rewritten query). Before this they
    # went to Document - with no file attached - or Legislation, which
    # answered "not contained in the available record" 4/4 on prod
    # (2026-12-07). Applied last so no later rule re-adds a search agent.
    if (state.get("followup_kind") == "recall"
            and not state.get("conversational_followup")):
        log.info("Recall follow-up - routing to the Conversation agent",
                 classifier_task=task, classifier_agents=tasks_planned)
        task = "Conversation"
        tasks_planned = ["Conversation"]

    # A follow-up the rewriter marked as a legal question about the matter is
    # not "non-legal". Eval 2026-12-08: "How much rent is pending as of today?"
    # (rewritten "Calculate the total rent pending ... up to the present date")
    # was classified "basic arithmetic rather than a legal task"; the
    # Non_legal agent, without the matter or today's date, replied that June
    # 2026 was in the future. Scenario answers questions on the user's matter.
    # An unrelated question mid-chat is labelled new_matter, not legal.
    if (state.get("followup_kind") == "legal" and task == "Non_legal"
            and not state.get("conversational_followup")):
        log.info("Legal follow-up classified non-legal - routing to Scenario",
                 classifier_agents=tasks_planned)
        task = "Scenario"
        tasks_planned = ["Scenario"]

    # The tax-appellate fan-out guardrail was removed on 2026-07-25 along
    # with the _is_tax_appellate_query keyword detector it depended on.
    # Callers explicitly opt in to citation fanout via cite_appendix=true;
    # _select_citation_agents already chooses corpus-only agents.

    # Step 4: Per-agent query rewriting (only for multi-agent plans)
    agent_queries = {}
    case_focus = ""
    if _case_focus_task is not None:
        if len(tasks_planned) > 1 and _CASE_FOCUS_AGENTS.intersection(tasks_planned):
            try:
                case_focus = await asyncio.wait_for(_case_focus_task, timeout=15)
            except asyncio.TimeoutError:
                log.warning("Case focus extraction timed out; agents search with the question only")
            if case_focus:
                log.info("Case focus for search queries", focus=case_focus[:300])
        else:
            _case_focus_task.cancel()
    if len(tasks_planned) > 1:
        progress("orchestrator", f"Preparing search queries for {len(tasks_planned)} agents...", found=len(tasks_planned), step="plan")
        try:
            agent_queries = await asyncio.wait_for(
                asyncio.to_thread(_rewrite_queries_for_agents, query, tasks_planned, case_focus),
                timeout=15,
            )
        except asyncio.TimeoutError:
            log.warning("Per-agent query rewriting timed out")
        # Drafting-primary: citation agents get a search brief, never the
        # drafting instruction. They inherit the shared rule 'if the user asks
        # for a draft, return ONLY the draft' and, handed the raw prompt (which
        # happens whenever the rewrite fails), they write a second pleading
        # that the appendix then carried verbatim (advocate report, 2026-09-11).
        if task == "Drafting":
            # In research_and_draft mode the statute agents write part of the
            # research section, so they keep their research query.
            _research_agents = (set(_RESEARCH_AGENTS)
                                if _research_mode(extracted_intent) == "research_and_draft" else set())
            for _ca in [a for a in tasks_planned if a in _CITATION_APPENDIX_AGENTS and a not in _research_agents]:
                _base = agent_queries.get(_ca) or query
                agent_queries[_ca] = _CITATIONS_ONLY_PREFIX + _base[:1500]
            # research_and_draft: each side writes only its part. The USER
            # DIRECTIVES line alone did not hold - asked for "analysis, then
            # the notice", the research agent also wrote the notice and the
            # drafter also wrote the analysis (local A/B 2026-10-26). Appended
            # after the user's text so the drafter's template search still
            # leads with it.
            if _research_agents:
                agent_queries["Drafting"] = (agent_queries.get("Drafting") or query) + _DOCUMENT_ONLY_SCOPE
                for _ra in [a for a in tasks_planned if a in _research_agents]:
                    agent_queries[_ra] = (agent_queries.get(_ra) or query) + _RESEARCH_ONLY_SCOPE

    # NOTE: Previously this block concatenated 30K chars of PDF text into
    # agent_queries["Drafting"] so the drafting agent would receive the
    # uploaded-document content. That approach had three flaws (BUG-02, BUG-05,
    # BUG-16): (a) it bloated the BM25 template-search query and biased
    # selection toward irrelevant templates, (b) it buried the facts at the
    # end of the prompt where the LLM ignored them, and (c) it forced the
    # entire pipeline through one giant string. The drafting agent now reads
    # file_context directly via FileContextData.from_state(state) and passes
    # the document text as an explicit FACTS field to outline + section
    # generation. The agent_queries["Drafting"] entry now holds only the
    # user's clean question (used for template search and selection).
    if "Drafting" in tasks_planned and fc and fc.has_content and fc.chromadb_collections:
        log.info("Drafting will receive uploaded document via file_context",
                 collections=len(fc.chromadb_collections),
                 file_names=fc.file_names)

    log.info("Plan phase completed",
             task=task, agents_planned=tasks_planned,
             agent_count=len(tasks_planned),
             agent_queries_generated=len(agent_queries),
             has_response_instructions=bool(response_instructions))

    result = {
        "query": query,  # normalized English query replaces original
        "task": task,
        "tasks_planned": tasks_planned,
        "agent_queries": agent_queries,
        "response_instructions": response_instructions,
    }
    # Bug 2 fix (2026-09-09): return the DynamicPlan via the state dict
    # rather than mutating state in-place. LangGraph declares this key
    # in LegalAgentState so the reducer preserves it through fan-out.
    if dynamic_plan is not None:
        result["_dynamic_plan"] = dynamic_plan
    # Phase 1: surface the structured intent on state when it was successfully
    # extracted. Downstream consumers can opt in to reading it ahead of Phase 2
    # by checking state.get("user_intent"). Stays None otherwise.
    if extracted_intent is not None:
        result["user_intent"] = extracted_intent
        # Phase 2.3 follow-through: re-resolve the response language now that
        # the typed intent exists, and write it back to state so EVERY
        # downstream consumer picks it up — the domain agents (Legislation,
        # Newacts, ...) localize their own prompts from this field, the
        # synthesizer's localize_prompt reads it, and the final guardrail
        # respects it. Without the write-back the user gets the wrong
        # language even though every layer had the right signal available.
        #
        # `_resolve_user_language` owns the precedence rules: an explicit
        # directive ("Section 131 in Hindi" — typed in Latin script, so
        # langdetect says "en") wins outright, and a same-script
        # disagreement (hi vs mr) is broken by the extractor only where the
        # deterministic markers had no evidence. Everything else keeps the
        # detected value.
        _resolved_lang = _resolve_user_language(
            {**state, "user_intent": extracted_intent}
        )
        if _resolved_lang != state.get("user_language", "en"):
            log.info("Response language overridden by intent layer",
                     detected=state.get("user_language", "en"),
                     resolved=_resolved_lang,
                     explicit=extracted_intent.language_explicit)
            result["user_language"] = _resolved_lang
    return result


# ---------------------------------------------------------------------------
# Multi-agent dedup helpers — used by the primary-task-aware synthesis to
# skip supporting agents whose content substantially overlaps the primary
# (e.g. Legislation duplicating Constitution's Article 21 explanation).
# Cheap O(N) token-set comparison; no LLM call.
# ---------------------------------------------------------------------------

_STOP_WORDS = frozenset((
    "the", "a", "an", "and", "or", "but", "is", "are", "was", "were",
    "be", "been", "being", "have", "has", "had", "do", "does", "did",
    "will", "would", "could", "should", "may", "might", "must", "shall",
    "to", "of", "in", "on", "at", "by", "for", "with", "from", "as",
    "it", "its", "this", "that", "these", "those", "such", "which",
    "who", "whom", "what", "when", "where", "how", "why", "than", "then",
    "if", "any", "all", "no", "not", "also", "into", "under", "over",
    "between", "among", "where", "while", "however", "therefore", "thus",
    "i", "we", "you", "he", "she", "they", "them", "us", "our", "your",
    "their", "his", "her", "my", "its",
))


# Audit 2026-09-15: markers pasted into the merge/synthesis input must
# never survive into the answer if the model echoes them.
_CLIP_MARKER_RE = re.compile(r"[ \t]*\[\.\.\. truncated for (?:merge|synthesis)\][ \t]*\r?\n?")


# A citation agent that FAILED is not an agent that found nothing. Until
# 2026-11 synthesis dropped errored agents with a log line and nothing else;
# the merge model, seeing only High Court and statute sources for a query
# that asked for Supreme Court judgments, wrote that "no verified Supreme
# Court judgments from that window are present in the authoritative record"
# (prod, 2026-10-27; the index held 54; the SCI agent had timed out).
_CITATION_AGENT_LABELS = {
    "SCI_Judgment": "Supreme Court",
    "Judgment": "High Court",
    "GST_Judgment": "GST appellate",
    "Tribunal_Judgment": "tribunal",
}


def _missing_sources_note(errored: dict) -> str:
    """Appended to the merge / synthesis input: which citation searches
    failed, and that the gap is a failure, not a finding."""
    lines = []
    for name, err in (errored or {}).items():
        label = _CITATION_AGENT_LABELS.get(name)
        if label:
            lines.append(f"- {label} judgments ({name}): the search failed before "
                         f"returning results ({str(err or 'error')[:120]}).")
    if not lines:
        return ""
    return ("\n\n### SOURCES THAT COULD NOT BE RETRIEVED THIS RUN:\n" + "\n".join(lines)
            + "\nTheir judgments are missing from the input above because the search did "
            "not complete, NOT because none exist. Do not write that no such judgments "
            "exist, were found, or are in the database. State in one sentence that the "
            "search could not be completed in this run and that the user should retry "
            "for those authorities.")


def _missing_sources_banner(errored: dict) -> str:
    """One line above the answer, on every return path, naming the courts
    whose search failed. Empty when no citation agent failed."""
    courts = [_CITATION_AGENT_LABELS[n] for n in (errored or {}) if n in _CITATION_AGENT_LABELS]
    if not courts:
        return ""
    return ("> ⚠ The " + " and ".join(courts) + " judgment search could not be completed "
            "in this run, so those authorities are missing below. Please retry the query "
            "for them.\n\n")


def _audit_intent(intent, user_language: str):
    """The critic and refiner must audit under the language the answer was
    actually written in (the resolved user_language), not the extractor's
    guess; when they disagree the refiner rewrites into the wrong language."""
    if intent is None or not user_language:
        return intent
    if getattr(intent, "language", None) == user_language:
        return intent
    try:
        return intent.model_copy(update={"language": user_language})
    except Exception:
        return intent


def _content_token_set(text: str) -> set[str]:
    """Token bag for overlap comparison. Lowercase, drop stop words, keep
    legal-meaningful tokens (act names, section numbers, doctrine names).
    """
    if not text:
        return set()
    # Unicode-aware (Devanagari and other Indic runs count as words) and
    # URL-free, so a Hindi supporter is judged on its prose, not on the
    # English anchors and links every agent shares.
    text = re.sub(r"https?://\S+", " ", text)
    tokens = re.findall(r"[\u0900-\u0DFF]{3,}|[^\W\d_]{3,}|\d{2,}", text.lower())
    return {t for t in tokens if t not in _STOP_WORDS}


def _token_overlap_ratio(primary: set[str], supporting: set[str]) -> float:
    """Fraction of supporting tokens that appear in primary. 0.0-1.0.

    Asymmetric: measures how much of `supporting` is redundant given
    `primary`. A supporting response that's 50%+ contained in primary
    is treated as redundant and skipped.
    """
    if not supporting:
        return 0.0
    overlap = len(supporting & primary)
    return overlap / len(supporting)


def _build_source_registry(agent_results: dict[str, AgentResult]) -> SourceRegistry:
    """Auto-lift every agent's retrieved SourceMetadata into a unified
    SourceRegistry.

    Called once at the top of synthesis. Downstream consumers (synthesis
    prompt, self_refine critic/refiner, per-agent primary-picker) read from
    the returned registry so citations, quoted statutes, and PDF URLs in the
    final answer are grounded to what was actually retrieved — not
    fabricated from training memory.

    Adapters live in `core.source_registry`. Records with no id / no title
    are silently dropped (see `source_from_*` adapters).
    """
    registry = SourceRegistry()
    for agent_name, result in agent_results.items():
        if not result or not getattr(result, "sources", None):
            continue
        for meta in result.sources:
            st = getattr(meta, "source_type", "")
            record = None
            if st == "sci_judgment":
                record = source_from_sci(meta)
            elif st in ("judgment", "gst_judgment", "tribunal_judgment"):
                record = source_from_hc(meta)
            elif st in ("legislation", "newacts", "constitution", "maxim"):
                record = source_from_legislation(meta)
            elif st in ("scenario", "scenario_web", "legal_concepts", "document"):
                record = source_from_web(meta)
            else:
                # Unknown source_type — try each adapter in order; the
                # first that returns non-None wins. Keeps the registry
                # tolerant of new source types added downstream.
                for adapter in (source_from_sci, source_from_hc,
                                source_from_legislation, source_from_web):
                    record = adapter(meta)
                    if record:
                        break
            if record:
                registry.add(record)
    return registry


async def _with_section_case_list(user_query: str, agent_results_text: str, source_registry):
    """Append the checked list of judgments naming the asked section, and
    register them as sources (first, so the prompt's record cap keeps them).
    Unchanged inputs when the request names no section, the list is
    incomplete, or anything fails."""
    try:
        from core.section_cases import (asked_section, find_section_judgments,
                                        format_block, to_sources)
        ask = asked_section(user_query or "")
        if ask is None:
            return agent_results_text, source_registry
        found, complete = await asyncio.wait_for(
            asyncio.to_thread(find_section_judgments, ask), timeout=15)
        if not complete:
            log.info("Section case list not used: database holds more than one search returns",
                     section=ask.section, found=len(found))
            return agent_results_text, source_registry
        progress("orchestrator", f"Checked {len(found)} judgments that name Section {ask.section}",
                 substep=True, step="synthesize")
        checked = SourceRegistry()
        checked.extend(to_sources(found))
        log.info("Section case list added", section=ask.section, found=len(found),
                 asked=ask.count)
        return (agent_results_text + chr(10) * 2 + format_block(ask, found),
                merge_source_registries(checked, source_registry))
    except Exception as e:
        log.warning("Section case list skipped", error=f"{type(e).__name__}: {e}"[:200])
        return agent_results_text, source_registry


async def orchestrator_synthesize_node(state: LegalAgentState) -> dict:
    """Phase 2 — Merge results from all domain agents into final response.

    Single agent → pass through directly.
    Multiple agents → LLM synthesis into coherent, unified response.
    """
    agent_results: dict[str, AgentResult] = state.get("agent_results", {})
    query = state.get("query", state["original_query"])
    response_instructions = state.get("response_instructions", "")
    # Phase 2: prefer extractor's explicit language over langdetect when the
    # user named a target language (e.g. "Section 131 in Hindi" — langdetect
    # says "en" because the query is in Latin script, but the extractor
    # caught the explicit "in Hindi" directive).
    user_language = _resolve_user_language(state)

    # Phase D (RAG attachment routing plan, 2026-06-28): no longer
    # pre-pending uploaded file text into the synthesis query. Agents that
    # need the attachment (Drafting, Document) read it themselves via
    # get_full_attachment(collection_id). Synthesis only merges results.
    fc = FileContextData.from_state(state)

    # Phase 2 (source-registry pipeline): auto-lift every retrieved
    # SourceMetadata into a single SourceRegistry. Downstream prompt
    # interpolation (SYNTHESIS_PROMPT `{retrieved_sources}` slot) and
    # self_refine critic/refiner read from this registry so citations,
    # quoted statutes, and PDF URLs in the final answer are traceable to
    # what was actually retrieved — never fabricated from training memory.
    #
    # Two inputs, merged:
    #   1. `state["source_registry"]` — written directly by agents during
    #      fan-out and merged by the `merge_source_registries` reducer
    #      (core/state.py). This carries sources an agent retrieved but does
    #      NOT report in `AgentResult.sources` — e.g. Drafting reports only
    #      its reference template there, while the BNS sections, legislation
    #      and judgments it pulled via `_gather_relevant_context` would
    #      otherwise be invisible to synthesis and to the critic below.
    #   2. `_build_source_registry(agent_results)` — derived from every
    #      agent's reported `AgentResult.sources`.
    #
    # Deriving from agent_results alone was the previous behaviour; the state
    # channel is additive, so agents that write nothing lose nothing.
    source_registry = merge_source_registries(
        state.get("source_registry"),
        _build_source_registry(agent_results),
    )

    log.info("Synthesize phase started",
             agents_received=list(agent_results.keys()),
             registry_size=len(source_registry),
             has_response_instructions=bool(response_instructions))

    progress("orchestrator", f"Merging results from {len(agent_results)} agents...", found=len(agent_results), step="synthesize")

    if not agent_results:
        log.warning("No agent results to synthesize")
        return {
            "final_response": "No results were found for your query. Please try rephrasing.",
            "source_metadata": [],
            "tokens_consumed": 0,
        }

    # Filter out empty/errored results
    valid_results = {
        name: r for name, r in agent_results.items()
        if r.content and not r.error
    }
    errored = {
        name: r.error for name, r in agent_results.items()
        if r.error
    }
    empty = [
        name for name, r in agent_results.items()
        if not r.content and not r.error
    ]

    if errored:
        log.warning("Some agents returned errors", errored_agents=errored)
    if empty:
        log.debug("Some agents returned empty results", empty_agents=empty)

    if not valid_results:
        # Drafting + uploaded files: DO NOT fire the generic web-search
        # last resort. Web search knows nothing about the user's PDFs and
        # would produce a generic essay that ignores their case documents,
        # while looking legitimate. Return a specific temporary-failure
        # message instead so the user knows to retry.
        # See Buglist/prod_bug_inventory_2026-07-29.md Bug #5.
        planned = state.get("tasks_planned") or []
        task = state.get("task")
        is_drafting_request = (
            task == "Drafting" or "Drafting" in planned
        )
        if is_drafting_request and fc and fc.has_content:
            file_hint = (
                f" (attached: {', '.join(fc.file_names[:3])})"
                if fc.file_names else ""
            )
            log.warning(
                "All agents empty on Drafting-with-files — suppressing web fallback",
                planned=planned, file_count=len(fc.file_names),
            )
            return {
                "final_response": (
                    "I couldn't complete this draft right now — the AI "
                    "backend is experiencing high load. Please try again "
                    f"in about 30 seconds. Your uploaded documents{file_hint} "
                    "are still attached to this thread."
                ),
                "source_metadata": [],
                "tokens_consumed": 0,
            }

        # Document-only plan with files attached and nothing usable back: the
        # one agent that read the user's file failed (timed out on a large
        # scan, Chroma outage, model error) or returned nothing. A web search
        # on the bare question answers as if no file existed (2026-11-20: a
        # 390-page writ petition + "Provide me this in short" came back as
        # "No document ... was provided with the request"). Say what happened
        # instead; the files stay attached to the thread. Mixed plans keep
        # the web fallback: the other agents' question may still be
        # answerable without the file.
        if fc and fc.has_content and set(planned or [task]) <= {"Document"}:
            file_hint = (
                f" ({', '.join(fc.file_names[:3])})" if fc.file_names else ""
            )
            doc_err = str(errored.get("Document", "") or "")
            timed_out = "timeout" in doc_err.lower() or "timed out" in doc_err.lower()
            log.warning(
                "Document agent returned nothing on a files-attached question — "
                "suppressing web fallback",
                planned=planned, file_count=len(fc.file_names),
                document_error=doc_err[:120] or None, timed_out=timed_out,
            )
            if timed_out:
                reason = (
                    f"I could not finish reading your uploaded document{file_hint} "
                    "in time, so I have not answered yet: an answer without your "
                    "document would not be about your case. Please send the "
                    "question again, or ask about a specific part of it (for "
                    "example \"summarise pages 1 to 30\" or \"what relief is sought\")."
                )
            else:
                reason = (
                    f"I could not read your uploaded document{file_hint} this "
                    "time, so I have not answered yet: an answer without your "
                    "document would not be about your case. Please send the "
                    "question again; if it fails again, upload the file once more."
                )
            return {
                "final_response": reason,
                "source_metadata": [],
                "tokens_consumed": 0,
            }

        log.warning("All agents empty — invoking web search last resort")
        from core.agent_fallback import web_search_fallback
        fallback = await web_search_fallback(
            query, "Orchestrator",
            "You are Lawttorney, an Indian legal AI assistant. "
            "Answer the user's legal question comprehensively with citations.",
            user_language=_resolve_user_language(state),
            intent=state.get("user_intent"),
        )
        if fallback.content:
            return {
                "final_response": fallback.content,
                "source_metadata": _serialize_sources(fallback),
                "tokens_consumed": fallback.tokens_consumed,
            }
        return {
            "final_response": "The agents could not find relevant information. Please try a different query.",
            "source_metadata": [],
            "tokens_consumed": 0,
        }

    # Single agent — pass through directly (with auto-citation for Drafting)
    # BUT if file context has inline text, always synthesize so file content is used
    # If file context has inline text but single result is NOT from Document agent,
    # force synthesis so file content gets incorporated. Otherwise pass through.
    #
    # Also force synthesis when the user explicitly asked for a comparison table —
    # pass-through would deliver the raw agent prose, bypassing SYNTHESIS_TABLE_PROMPT
    # and leaving the user without the table they requested.
    has_unprocessed_file = (fc is not None and fc.chromadb_collections
                           and "Document" not in valid_results)
    # Phase 2: prefer structured intent (state["user_intent"]) over the legacy
    # regex when extractor confidence is high. Also force synthesis whenever the
    # resolved target language is non-English (named OR auto-detected) —
    # pass-through skips the localize_prompt step that the synthesis path
    # applies, so it is the last layer that can enforce the language.
    _wants_table_single = _resolve_wants_table(state)
    # NOTE on language: routing a non-English single-agent result AWAY from
    # pass-through does NOT get it translated — it just lands in the
    # "primary-only" fast path below, which also returns the agent's text
    # verbatim. Both verbatim returns are guarded by
    # `_enforce_response_language` instead, which is where the real backstop
    # lives. This predicate stays as it was: force synthesis only when the
    # user EXPLICITLY named a non-English language, where the extra merge
    # pass is justified.
    _explicit_lang_override = (
        _resolve_non_english_target(state)
        and bool(getattr(state.get("user_intent"), "language_explicit", False))
    )
    if (
        len(valid_results) == 1
        and not has_unprocessed_file
        and not _wants_table_single
        and not _explicit_lang_override
    ):
        name, result = next(iter(valid_results.items()))

        # Drafting solo: previously this called _auto_cite_draft which used an
        # LLM to rewrite the draft and add citations. That LLM rewrite would
        # routinely strip facts the drafting agent had carefully extracted
        # from the user's uploaded file (BUG-03). Pass the draft through
        # unmodified, just stripping internal [CITE: No matching case] markers.
        if name == "Drafting":
            cleaned = _strip_internal_cite_markers(result.content)
            log.info("Drafting solo — passing through unmodified (BUG-03 fix)",
                     draft_len=len(result.content), cleaned_len=len(cleaned))
            # The draft body stays untouched; the lookup only appends links
            # for the judgments it cites (see core/judgments_cited.py).
            from core.judgments_cited import append_judgments_cited
            cleaned = await append_judgments_cited(
                cleaned, user_query=state.get("original_query") or query,
                source_text=_uploaded_text(state))
            return {
                "final_response": _missing_sources_banner(errored) + cleaned,
                "source_metadata": _serialize_sources(result),
                "tokens_consumed": result.tokens_consumed,
                # Persist rather than discard — see the pass-through note below.
                "source_registry": source_registry,
            }

        log.info("Single agent pass-through",
                 agent=name, content_len=len(result.content),
                 tokens=result.tokens_consumed,
                 registry_size=len(source_registry))
        return_dict = {
            "final_response": _missing_sources_banner(errored) + await _enforce_response_language(
                result.content, state, source_registry),
            "source_metadata": _serialize_sources(result),
            "tokens_consumed": result.tokens_consumed,
            # The registry was built above and, until now, thrown away on this
            # path — the cost was paid and the result discarded. Persisting it
            # costs nothing and is the prerequisite for running the critic on
            # single-agent answers, which today return with no citation
            # grounding at all.
            "source_registry": source_registry,
        }
        return return_dict

    # --- Draft-Aware Synthesis ---
    # When Drafting is one of the agents, the drafting agent's output is the
    # primary content. Other agents' results become citation references that
    # we APPEND in a separate block — we MUST NOT rewrite the draft via an LLM
    # (BUG-03: an earlier _inject_citations_into_draft LLM call routinely
    # stripped real names/dates/amounts and replaced them with template
    # placeholders, losing all the file-grounded facts the drafting agent
    # had carefully extracted).
    if "Drafting" in valid_results:
        drafting_result = valid_results.pop("Drafting")

        # research_and_draft: the user asked for the research as its own
        # output, before the document. The research agents' content leads,
        # the draft follows; neither goes into the citation appendix.
        research_results = {}
        if _research_mode(state.get("user_intent")) == "research_and_draft":
            research_results = {k: valid_results.pop(k) for k in _RESEARCH_AGENTS
                                if k in valid_results and (valid_results[k].content or "").strip()}

        # Restrict citation_results to CITATION-SHAPED agents only. The plan
        # phase already separates content agents (Scenario, Constitution,
        # Maxim, Legal_Concepts) from citation agents (Judgment, SCI_Judgment,
        # GST_Judgment, Legislation, Newacts, Document) but the previous
        # `citation_results = valid_results` swept up EVERY non-Drafting
        # agent — including content agents whose output is long-form legal
        # analysis, not citation snippets. Dumping a full 10-15k-char legal
        # analysis under `### SCENARIO CITATIONS:` inside the REFERENCES
        # appendix produced a de-facto SECOND complete draft, which clients
        # correctly read as "repeated draft."
        # Client-reported bug 2026-08-19; fix confirmed against the medical-
        # negligence and partition drafting prompts (draft_len roughly
        # doubled → back to primary-draft-only length).
        _CITATION_SHAPED_AGENTS = {
            "Judgment", "SCI_Judgment", "GST_Judgment", "Tribunal_Judgment",
            "Legislation", "Newacts", "Document",
        }
        _discarded_content = [
            k for k in valid_results if k not in _CITATION_SHAPED_AGENTS
        ]
        citation_results = {
            k: v for k, v in valid_results.items()
            if k in _CITATION_SHAPED_AGENTS
        }
        if _discarded_content:
            log.info(
                "Drafting synthesis: dropped content agents from citation "
                "appendix (long-form analysis is not citation-shaped and "
                "dumping it doubles the draft)",
                dropped=_discarded_content,
                kept=list(citation_results.keys()),
            )

        # When the user attached a file, the Document agent's analysis is
        # redundant with the drafting agent's content (drafting already
        # consumed the file's raw text directly). Including it in the
        # citation block can dilute the response with template-style language.
        fc_check = FileContextData.from_state(state)
        if fc_check and fc_check.has_content and "Document" in citation_results:
            log.info("Drafting+file: dropping Document from citation block "
                     "(content already incorporated into the draft)")
            citation_results = {k: v for k, v in citation_results.items() if k != "Document"}

        log.info("Draft-aware synthesis starting",
                 draft_len=len(drafting_result.content),
                 citation_agents=list(citation_results.keys()))

        all_serialized_sources = _serialize_sources(drafting_result)
        total_tokens = drafting_result.tokens_consumed

        citations_text = ""
        for name, result in citation_results.items():
            _appendix_body = _citation_appendix_text(name, result)
            if _appendix_body:
                citations_text += f"\n\n### {name.upper()} CITATIONS:\n{_appendix_body}"
            if result.content or _appendix_body:
                total_tokens += result.tokens_consumed
                all_serialized_sources.extend(_serialize_sources(result))

        # APPEND-ONLY synthesis: preserve the draft verbatim, strip internal
        # [CITE: ...] placeholder markers (BUG-09), append a References section.
        try:
            enriched = _strip_internal_cite_markers(drafting_result.content)
            # Look up only the judgments the DRAFT cites, before the
            # references appendix is attached (that appendix carries its own
            # links and would otherwise be scanned too).
            from core.judgments_cited import append_judgments_cited
            enriched = await append_judgments_cited(
                enriched, user_query=state.get("original_query") or query,
                source_text=_uploaded_text(state))
            if citations_text.strip():
                enriched += "\n\n---\n\n## REFERENCES & CITATIONS\n" + citations_text
            if research_results:
                research = "\n\n".join(r.content.strip() for r in research_results.values())
                for r in research_results.values():
                    total_tokens += r.tokens_consumed
                    all_serialized_sources.extend(_serialize_sources(r))
                enriched = ("## Part 1 — Legal Research and Framing of Facts\n\n" + research
                            + "\n\n---\n\n## Part 2 — Draft\n\n" + enriched)
                log.info("Research-and-draft synthesis: research placed before the draft",
                         research_agents=list(research_results.keys()), research_len=len(research))

            log.info("Draft synthesis completed (append-only)",
                     enriched_len=len(enriched),
                     citation_agents=list(citation_results.keys()),
                     total_tokens=total_tokens)

            return {
                "final_response": _missing_sources_banner(errored) + enriched,
                "source_metadata": all_serialized_sources,
                "tokens_consumed": total_tokens,
            }

        except Exception as e:
            log.error("Draft synthesis failed, returning raw draft", error=str(e))
            return {
                "final_response": drafting_result.content,
                "source_metadata": all_serialized_sources,
                "tokens_consumed": total_tokens,
            }

    # --- Primary-Task-Aware Synthesis ---
    # The agent matching the LLM's primary task is the PRIMARY content; other
    # agents' content is appended under labelled headings. This replaces the
    # earlier judgment-only special case, which hijacked Scenario-primary
    # queries (e.g. "Prepare a cross-examination strategy for NDPS case")
    # by making Judgment's 5-case-summary template the main response — 80%
    # of the output was bail-case narratives, ~10% was the tactical content
    # the user actually asked for. Each agent's system prompt shapes its own
    # response (JUDGMENT_SYSTEM_PROMPT, SCI_JUDGMENT_SYSTEM_PROMPT,
    # SCENARIO_SYSTEM_PROMPT, NEWACTS_SYSTEM_PROMPT, etc), so letting the
    # primary task's agent own the layout preserves the structure the user
    # expects for THAT kind of query.
    #
    # Append-only: emit primary verbatim, then append each supporting agent's
    # content. No LLM rewrite, no token cost.
    #
    # Skip when the user asked for a comparison table (SYNTHESIS_TABLE_PROMPT
    # owns layout) or when unprocessed file context needs the LLM synthesizer.
    _PRIMARY_AGENT_FOR_TASK: dict[str, str] = {
        "Scenario":       "Scenario",
        "Judgment":       "Judgment",
        "SCI_Judgment":   "SCI_Judgment",
        "Newacts":        "Newacts",
        "Legislation":    "Legislation",
        "Constitution":   "Constitution",
        "Maxim":          "Maxim",
        "GST_Judgment":   "GST_Judgment",
        "Tribunal_Judgment": "Tribunal_Judgment",
        "Legal_Concepts": "Legal_Concepts",
        "Other":          "Scenario",   # fallback per planner contract
    }
    _SUPPORTING_HEADINGS: dict[str, str] = {
        "Newacts":      "## Statutory Provisions Referenced",
        "Legislation":  "## Statutory Provisions Referenced",
        "Judgment":     "## Supporting Case Authority",
        "SCI_Judgment": "## Related Supreme Court Authority",
        "Constitution": "## Constitutional Provisions Referenced",
        "Maxim":        "## Legal Maxims & Doctrines Referenced",
        "Scenario":     "## Additional Analysis",
        "Document":     "## From Your Uploaded Document",
        "GST_Judgment": "## Related GST/AAAR Authority",
        "Tribunal_Judgment": "## Related Tribunal Orders",
    }

    primary_task_state = state.get("task")
    primary_agent_name = _PRIMARY_AGENT_FOR_TASK.get(primary_task_state or "")
    # Phase 2: intent-first resolution; regex fallback at low confidence.
    _wants_table_primary = _resolve_wants_table(state)

    if (
        primary_agent_name
        and primary_agent_name in valid_results
        and not has_unprocessed_file
        and not _wants_table_primary
    ):
        primary_result = valid_results.pop(primary_agent_name)
        supporting_results = valid_results

        log.info("Primary-task-aware synthesis starting",
                 task=primary_task_state, primary_agent=primary_agent_name,
                 primary_len=len(primary_result.content),
                 supporting_agents=list(supporting_results.keys()))

        primary = primary_result.content.rstrip()
        all_serialized_sources = _serialize_sources(primary_result)
        total_tokens = primary_result.tokens_consumed
        kept_supporting: dict[str, AgentResult] = {}
        skipped_redundant: list[str] = []

        # Unique-token dedup: keep a supporting agent's content iff it
        # contributes a meaningful number of UNIQUE informational tokens
        # beyond the primary. Measuring NEW tokens directly catches the
        # signal we care about: does the supporting agent add information?
        # Even when we drop the supporter's prose, we still merge its
        # sources — citations are valuable even when the surrounding prose
        # is redundant.
        primary_tokens = _content_token_set(primary)
        MIN_UNIQUE_TOKENS_TO_KEEP = 30

        for name, result in supporting_results.items():
            if not result.content:
                continue
            supporting_tokens = _content_token_set(result.content)
            unique_to_supporting = supporting_tokens - primary_tokens
            overlap_ratio = _token_overlap_ratio(primary_tokens, supporting_tokens)

            if (
                len(supporting_tokens) >= 50
                and len(unique_to_supporting) < MIN_UNIQUE_TOKENS_TO_KEEP
            ):
                skipped_redundant.append(
                    f"{name}(unique={len(unique_to_supporting)}, "
                    f"overlap={overlap_ratio:.0%})"
                )
                all_serialized_sources.extend(_serialize_sources(result))
                total_tokens += result.tokens_consumed
                continue
            kept_supporting[name] = result
            all_serialized_sources.extend(_serialize_sources(result))
            total_tokens += result.tokens_consumed

        if skipped_redundant:
            log.info("Dropped redundant supporting agents from synthesis",
                     skipped=skipped_redundant,
                     reason=f"unique tokens < {MIN_UNIQUE_TOKENS_TO_KEEP}")

        # Fast path — no supporting content survived dedup. Return primary
        # as-is; the primary agent already streamed its tokens to the
        # frontend, no merge cost, no token_reset.
        if not kept_supporting:
            log.info("Primary-only response — no non-redundant supporters",
                     task=primary_task_state, primary_agent=primary_agent_name,
                     final_len=len(primary), total_tokens=total_tokens)
            return {
                "final_response": _missing_sources_banner(errored) + await _enforce_response_language(
                    primary, state, source_registry),
                "source_metadata": all_serialized_sources,
                "tokens_consumed": total_tokens,
            }

        # Case-lookup short-circuit: SCI_Judgment and Judgment primaries
        # ship a mandated structural template (### Detailed Narrative,
        # ### Court Observations, **PDF Links:** block with clickable URLs
        # — see SCI_JUDGMENT_SYSTEM_PROMPT). The LLM merge path below
        # rewrites via SYNTHESIS_PROMPT, which has no rule to preserve
        # URLs or those exact headings — the merged output loses every
        # PDF link and renames the mandatory sections. Append-only concat
        # keeps primary verbatim so the user still gets clickable links
        # and the mandated structure, while supporting content lands
        # under its own labelled heading.
        if primary_agent_name in ("SCI_Judgment", "Judgment"):
            appendix_parts = []
            _appendix_log: list[str] = []
            # A primary that came from web search means that agent's index
            # does not hold the case the user named. See the loop below.
            _primary_is_web = bool(getattr(primary_result, "fallback_used", False))
            _query_case = (_query_case_tokens(state.get("original_query") or query)
                           if _primary_is_web else None)
            # ...but the OTHER judgment agent may hold it. A named case asked
            # without a court ("Share the judgment copy of Prithi Nath Singh
            # v. Suraj Ahir") is planned with the High Court agent as primary;
            # since the Supreme Court judgments left the High Court index
            # (2026-10-23, 2026-11-13) that agent finds nothing and answers
            # from web search, and the Supreme Court agent's answer, built on
            # the judgment and its PDF, was dropped below as "too long" or
            # "does not discuss the queried case" (local run 2026-11-17: 15
            # of 24 named Supreme Court cases came back with no PDF). An
            # indexed answer about the named case replaces a web primary —
            # the mirror of the rule below that drops a web supporter next to
            # an indexed primary.
            # Not when the user asked for a High Court decision ("... All LJ
            # 1980", "Bombay High Court"): there the web answer is about the
            # judgment they want and a Supreme Court record of the same
            # parties is related authority, appended below as before.
            _q_text = state.get("original_query") or query or ""
            if (_primary_is_web and _query_case is not None
                    and not _HC_MARKER_RE.search(_q_text) and not _HC_REPORTER_RE.search(_q_text)):
                _indexed = next(
                    (n for n, r in supporting_results.items()
                     if n in ("SCI_Judgment", "Judgment")
                     and not getattr(r, "fallback_used", False)
                     and _mentions_case(r.content, _query_case)
                     and _holds_queried_case(r, _query_case)),
                    None)
                if _indexed:
                    _web_name = primary_agent_name
                    _promoted = supporting_results.pop(_indexed)
                    kept_supporting.pop(_indexed, None)
                    kept_supporting.pop(_web_name, None)
                    _promoted_sources = _serialize_sources(_promoted)
                    all_serialized_sources = _promoted_sources + [
                        s for s in all_serialized_sources if s not in _promoted_sources]
                    primary_result, primary_agent_name = _promoted, _indexed
                    primary = _promoted.content.rstrip()
                    primary_tokens = _content_token_set(primary)
                    _primary_is_web, _query_case = False, None
                    _appendix_log.append(
                        f"{_web_name}(web fallback primary replaced by {_indexed}, "
                        "which found the named case in the index)")
            # Append only what the primary — and the turn before it — does
            # not already carry. Verbatim concatenation made 53-68% of a
            # measured answer duplicate material (dev box, 2026-09-16):
            # a statute block repeating the previous turn, and a second
            # judgment agent's full essay with its own "Landmark Case Law"
            # list. Filtering is deterministic; the primary is untouched, so
            # its mandated headings and PDF links survive exactly as before.
            _prev_answer = state.get("previous_artifact_content") or ""
            _known_cites, _known_provs, _known_names = _known_keys(
                primary, _prev_answer)
            for name, result in kept_supporting.items():
                # A web-grounded supporter has no case record or PDF behind
                # it. Next to a primary that already found the case in our
                # index it can only restate it or add unverified claims, and
                # its source list survives URL scrubbing as bare domain names
                # ("casemine.com", "scribd.com") — lawyer-reported on prod,
                # 2026-09-18, for a named Supreme Court case.
                if getattr(result, "fallback_used", False):
                    _appendix_log.append(f"{name}(web fallback, dropped)")
                    continue
                # The reverse case: the primary itself came from web search,
                # so the index does not hold the case the user named. An
                # indexed supporter helps only if it discusses THAT case; one
                # that surfaced other cases sharing a party name ("Vinay
                # Kumar v. Savita" for "Vinay Kumar v. Om Prakash", prod
                # 2026-09-22) is noise.
                if (_primary_is_web and _query_case is not None
                        and not _mentions_case(result.content, _query_case)):
                    _appendix_log.append(
                        f"{name}(primary is web fallback; does not discuss the queried case, dropped)")
                    continue
                heading = _SUPPORTING_HEADINGS.get(name, f"## {name} Notes")
                body, dropped = _filter_supporting_blocks(
                    _strip_link_only_lines(result.content.strip()),
                    set(_known_cites), set(_known_provs),
                    set(_known_names), primary_tokens,
                )
                _outcome = "kept"
                if not body or len(body) > _SUPPORTING_APPEND_MAX_CHARS:
                    # Prose is either wholly redundant or too long to be
                    # gap-filling. Either way the prose goes — but a case the
                    # primary never cited still reaches the user through this
                    # agent's structured sources, with court, year and PDF
                    # link intact.
                    # Not next to a web-search primary, though: a list of
                    # "related" index hits under an answer built from the
                    # web is the noise reported on prod (2026-09-22).
                    citations = "" if _primary_is_web else _new_source_citations(
                        result, _known_cites, _known_names).strip()
                    if citations:
                        body, _outcome = citations, (
                            "citations_only" if not body else "reduced_to_citations")
                    elif not body:
                        _appendix_log.append(
                            f"{name}(all {len(dropped)} blocks redundant, "
                            + ("citation list withheld: primary is web fallback)"
                               if _primary_is_web else "no new sources)"))
                        continue
                    else:
                        # Cutting at the ceiling left the answer ending
                        # mid-word ("The Court deprecat"). An over-long
                        # supporter with nothing citable is a second essay;
                        # drop it rather than print a fragment of it.
                        _appendix_log.append(
                            f"{name}(too long, no new sources, {len(body)} chars dropped)")
                        continue
                # Everything this supporter contributed is known to the next.
                _known_cites |= _citation_keys(body)
                _known_provs |= _provision_keys(body)
                _known_names |= _case_name_keys(body)
                appendix_parts.append(f"\n\n---\n\n{heading}\n\n{body}")
                _appendix_log.append(
                    f"{name}({_outcome}, {len(result.content)}->{len(body)} chars, "
                    f"{len(dropped)} blocks dropped)"
                )
            final_response = primary + "".join(appendix_parts)
            log.info("Primary-task-aware append-only (case-lookup primary)",
                     task=primary_task_state, primary_agent=primary_agent_name,
                     primary_len=len(primary),
                     supporting_agents=list(kept_supporting.keys()),
                     appended=_appendix_log,
                     had_previous_turn=bool(_prev_answer),
                     final_len=len(final_response), total_tokens=total_tokens)
            return {
                "final_response": _missing_sources_banner(errored) + final_response,
                "source_metadata": all_serialized_sources,
                "tokens_consumed": total_tokens,
            }

        # LLM merge path — replaces append-only concat. Primary is anchor
        # for layout/shape; supporters contribute case law, statutes, or
        # complementary analysis. Merger produces ONE coherent response
        # (no `## Supporting X` / `## Related Y` cliff-edges, no
        # cross-agent duplication of the same case treatment, no language
        # leak when supporters write in English and primary is Gujarati).
        # SYNTHESIS_PROMPT already carries all the merge rules — organize
        # by legal argument (not by agent source), don't repeat, don't
        # mention "agents", respond in target language, preserve citations.
        log.info("Primary-task-aware merge (LLM) starting",
                 task=primary_task_state, primary_agent=primary_agent_name,
                 primary_len=len(primary),
                 supporting_agents=list(kept_supporting.keys()))

        # Primary's tokens have already streamed to the frontend during
        # its own generation. The merger will restream; emit token_reset
        # so the frontend clears its buffer before we push merged tokens.
        try:
            from langgraph.config import get_stream_writer
            _writer = get_stream_writer()
            _writer({"type": "token_reset"})
        except RuntimeError:
            pass

        try:
            # Build merge input — flag primary as anchor so the LLM
            # recognises which agent owns layout/shape for THIS task.
            _MAX_AGENT_CONTENT = 30000  # audit 2026-09-15: 12K cut SCI answers (17-21K) mid-citation
            _primary_clip = primary if len(primary) <= _MAX_AGENT_CONTENT else \
                primary[:_MAX_AGENT_CONTENT] + "\n\n[... truncated for merge]"
            merge_input = (
                f"\n\n### PRIMARY AGENT ({primary_agent_name}) "
                f"— anchor for output shape and layout:\n{_primary_clip}"
            )
            for name, result in kept_supporting.items():
                content = result.content
                if len(content) > _MAX_AGENT_CONTENT:
                    content = content[:_MAX_AGENT_CONTENT] + "\n\n[... truncated for merge]"
                merge_input += f"\n\n### SUPPORTING AGENT ({name}):\n{content}"
            merge_input += _missing_sources_note(errored)
            # Same checked list as the generic synthesis below: case-law
            # requests reach either path depending on the plan.
            merge_input, source_registry = await _with_section_case_list(
                state.get("original_query") or query, merge_input, source_registry)

            llm = get_gemini_flash_full(
                temperature=0.2,
                max_output_tokens=12288,
                thinking_budget=0,
            )
            prompt = ChatPromptTemplate.from_template(
                localize_prompt(SYNTHESIS_PROMPT, user_language, state.get("user_intent"))
            )
            chain = prompt | llm
            from core.streaming import stream_chain_response
            response = await stream_chain_response(chain, {
                "query": query,
                "agent_results": merge_input,
                "response_instructions": response_instructions or
                    "Standard legal response with proper citations and markdown formatting.",
                # Phase 3 (citation-grounding pipeline): the registry is the
                # authoritative allowed-citation whitelist for the merge.
                # SYNTHESIS_PROMPT rules 12/13 forbid citations outside this
                # pool and mandate inline PDF-URL preservation.
                "retrieved_sources": source_registry.serialize_for_prompt(),
            }, timeout=180)

            merged = _CLIP_MARKER_RE.sub("", response.content)
            from core.token_tracker import record as _record_tokens
            merge_tokens = _record_tokens("Orchestrator", "merge_synthesis", response)
            total_tokens += merge_tokens

            log.info("Primary-task-aware merge (LLM) completed",
                     task=primary_task_state, primary_agent=primary_agent_name,
                     final_len=len(merged),
                     supporting_agents=list(kept_supporting.keys()),
                     total_tokens=total_tokens)

            # Phase 5 (citation-grounding pipeline): audit the merged
            # response against the source registry. self_refine is a no-op
            # when the intent has no directives AND the registry is empty,
            # so this is safe to call unconditionally. When the registry
            # carries retrievals, the critic checks for hallucinated
            # citations / bracket placeholders / invented PDF URLs via the
            # `unretrieved_citation` category, and the refiner rewrites on
            # violations using the registry as the allowed-citation pool.
            try:
                from core.self_refine import self_refine as _self_refine
                refined, _crit_history = await _self_refine(
                    merged,
                    query,
                    _audit_intent(state.get("user_intent"), user_language),
                    source_registry=source_registry,
                )
                if refined and refined != merged:
                    log.info("Merge output refined by self_refine (citation grounding)",
                             pre_len=len(merged), post_len=len(refined),
                             iterations=len(_crit_history))
                    merged = refined
            except Exception as _refine_err:
                log.warning("self_refine failed after merge — using unrefined merged output",
                            error=short_err(_refine_err))

            return {
                "final_response": _missing_sources_banner(errored) + merged,
                "source_metadata": all_serialized_sources,
                "tokens_consumed": total_tokens,
            }

        except Exception as e:
            # Merge failure — fall back to append-only so the user still
            # gets a response. Primary's already-streamed tokens remain
            # visible to the frontend; the final response event carries
            # the append-only concatenation.
            log.error("Merge synthesis failed — falling back to append-only",
                      error=str(e), primary_agent=primary_agent_name,
                      supporting_agents=list(kept_supporting.keys()))
            appendix_parts = []
            for name, result in kept_supporting.items():
                heading = _SUPPORTING_HEADINGS.get(name, f"## {name} Notes")
                appendix_parts.append(f"\n\n---\n\n{heading}\n\n{result.content.strip()}")
            final_response = primary + "".join(appendix_parts)
            return {
                "final_response": _missing_sources_banner(errored) + final_response,
                "source_metadata": all_serialized_sources,
                "tokens_consumed": total_tokens,
            }

    # --- Generic Multi-Agent Synthesis (non-drafting) ---
    progress("orchestrator", "Composing final response...", step="synthesize")
    log.info("Multi-agent synthesis starting",
             agents=list(valid_results.keys()),
             content_lengths={n: len(r.content) for n, r in valid_results.items()})

    agent_results_text = ""
    total_tokens = 0
    all_serialized_sources = []

    _MAX_AGENT_CONTENT = 30000  # per-agent cap; 8K cut SCI answers (17-21K) mid-citation (audit 2026-09-15)
    for name, result in valid_results.items():
        content = result.content
        if len(content) > _MAX_AGENT_CONTENT:
            content = content[:_MAX_AGENT_CONTENT] + "\n\n[... truncated for synthesis]"
        agent_results_text += f"\n\n### {name.upper()} AGENT RESULTS:\n{content}"
        total_tokens += result.tokens_consumed
        all_serialized_sources.extend(_serialize_sources(result))
    agent_results_text += _missing_sources_note(errored)

    # "Give me 50 case laws under Section 154B-29": hand the writer the
    # judgments that actually name the section, checked against their text,
    # when the database holds few enough that the list is complete. On prod
    # (2026-11-10) the writer otherwise padded 33 entries with unrelated
    # Supreme Court judgments and invented why each applied. Common sections
    # (138, 498A) have more judgments than one search returns, so the list
    # would be partial and the answer is left as before.
    agent_results_text, source_registry = await _with_section_case_list(
        state.get("original_query") or query, agent_results_text, source_registry)

    # Pick prompt template: table-mode if user asked for a comparison table,
    # else the general synthesis prompt. SYNTHESIS_TABLE_PROMPT constrains output
    # to a single markdown table with no preamble/postamble.
    # Phase 2: intent-first; regex falls back at low confidence or no intent.
    wants_table = _resolve_wants_table(state)
    synth_template = SYNTHESIS_TABLE_PROMPT if wants_table else SYNTHESIS_PROMPT
    _intent_for_log = state.get("user_intent")
    log.info("Synthesis prompt selected",
             template="SYNTHESIS_TABLE_PROMPT" if wants_table else "SYNTHESIS_PROMPT",
             source=("intent" if (
                 _intent_for_log is not None
                 and _intent_for_log.confidence >= _INTENT_CONFIDENCE_THRESHOLD
             ) else "regex_fallback"),
             response_instructions=response_instructions[:120] if response_instructions else "")

    try:
        with log_time(log, "LLM synthesis"):
            # Synthesis is pure generation (merge → format), not analysis. Disable
            # thinking_budget to reclaim the full 65K-token output budget for visible
            # content. Without this, Gemini 2.5 Flash can silently spend thousands
            # of tokens on hidden reasoning while emitting only a handful of visible
            # chars (observed in production logs).
            # Use temperature=0 for table mode (deterministic formatting).
            # max_output_tokens capped at 12288 (~48k chars) to bound the
            # synthesis output. Default 65535 allowed runaway markdown-table
            # column-padding loops that produced 140k-char responses with a
            # single 125k-char dash-only table separator row (see incident
            # thread 73a59cc4-fbfa-4d7b-b493-948a974c1496). 12k tokens is
            # comfortably above any legitimate synthesis of 3 agent outputs.
            llm = get_gemini_flash_full(
                temperature=0.0 if wants_table else 0.2,
                max_output_tokens=12288,
                thinking_budget=0,
            )
            prompt = ChatPromptTemplate.from_template(
                localize_prompt(synth_template, user_language, state.get("user_intent"))
            )
            chain = prompt | llm

            from core.streaming import stream_chain_response
            _chain_input = {
                "query": query,
                "agent_results": agent_results_text,
                "response_instructions": response_instructions or "Standard legal response with proper citations and markdown formatting.",
            }
            # Phase 3 (citation-grounding pipeline): SYNTHESIS_PROMPT carries
            # the {retrieved_sources} slot for rules 12/13 (fidelity + PDF
            # link preservation). SYNTHESIS_TABLE_PROMPT does not, so only
            # inject when the general prompt is selected.
            if not wants_table:
                _chain_input["retrieved_sources"] = source_registry.serialize_for_prompt()
            response = await stream_chain_response(chain, _chain_input, timeout=180)  # Multi-agent synthesis needs more time

        synthesized = response.text
        from core.token_tracker import record as _record_tokens
        synth_tokens = _record_tokens("Orchestrator", "synthesize", response)

        # Defense-in-depth cap: at 65K-token output ceiling (~260K chars at
        # ~4 chars/token) the LLM cannot legitimately exceed ~260K chars. We
        # cap at 250K to allow full-budget responses but still catch upstream
        # streaming bugs (e.g. cumulative-content chunk double-counting).
        _MAX_SYNTHESIS_LEN = 250_000
        if len(synthesized) > _MAX_SYNTHESIS_LEN:
            log.warning("Synthesis output too large, truncating",
                        original_len=len(synthesized), cap=_MAX_SYNTHESIS_LEN)
            synthesized = synthesized[:_MAX_SYNTHESIS_LEN] + "\n\n*[Response truncated for length]*"
            synthesized = _CLIP_MARKER_RE.sub("", synthesized)

        total_tokens += synth_tokens
        log.info("Synthesis completed",
                 synthesized_len=len(synthesized),
                 synthesis_tokens=synth_tokens, total_tokens=total_tokens)

        # Phase 5 (citation-grounding pipeline): audit the synthesized
        # response against the source registry. Skipped when wants_table
        # (tables shouldn't carry case-law citations to hallucinate) or
        # when the response was truncated (refiner might chop legitimate
        # content). Otherwise the critic looks for hallucinated citations,
        # bracket placeholders, and invented PDF URLs, and the refiner
        # rewrites on violations using the registry as the whitelist.
        if not wants_table and len(source_registry) > 0:
            try:
                from core.self_refine import self_refine as _self_refine_pkg
                refined_synth, _crit_hist = await _self_refine_pkg(
                    synthesized,
                    query,
                    _audit_intent(state.get("user_intent"), user_language),
                    source_registry=source_registry,
                )
                if refined_synth and refined_synth != synthesized:
                    log.info("Synthesis refined by self_refine (citation grounding)",
                             pre_len=len(synthesized), post_len=len(refined_synth),
                             iterations=len(_crit_hist))
                    synthesized = refined_synth
            except Exception as _refine_err:
                log.warning("self_refine failed after synthesis — using unrefined output",
                            error=short_err(_refine_err))

    except Exception as e:
        log.error("LLM synthesis failed, concatenating results", error=str(e))
        parts = []
        for name, result in valid_results.items():
            parts.append(result.content)
        synthesized = "\n\n---\n\n".join(parts)

    return {
        "final_response": _missing_sources_banner(errored) + synthesized,
        "source_metadata": all_serialized_sources,
        "tokens_consumed": total_tokens,
    }


# --- citation appendix rendering ------------------------------------------
# A citation agent handed a drafting-shaped query sometimes writes a whole
# second pleading (the shared discipline block says 'if the user asks for a
# draft, return ONLY the draft'). The Draft-aware append-only synth used to
# glue that verbatim under '### SCI_JUDGMENT CITATIONS:' - the 'double
# draft' an advocate reported on an SLP, 2026-09-11. The appendix is now
# built from citation-shaped content only, falling back to the agent's
# structured sources.
# Pleading markers by KIND. A second pleading carries several distinct kinds
# (caption + synopsis + questions of law + prayer ...); a citation summary
# organised under "Grounds for Quashing" or mentioning "Prayer" once carries
# at most one. GROUNDS is deliberately absent: it is a common heading in
# citation summaries. Measured 2026-09-11 on 9 real SCI_Judgment outputs:
# 0 marker hits on all 9; the old 6,000-char length rule alone misclassified
# 4 of 9 (full answers of 17-21K chars), so the length rule is now only a
# 30K backstop that logs loudly.
_DRAFT_SHAPE_KINDS = {
    "caption": re.compile(r"(?im)^[ \t#*]*IN THE (?:HON'BLE )?(?:SUPREME COURT|HIGH COURT|COURT OF)\b"),
    "parties": re.compile(r"(?im)^[ \t#*]*(?:BETWEEN:|VERSUS\b|\.{4,}[ \t]*(?:PETITIONER|RESPONDENT|APPLICANT)S?\b)"),
    "synopsis": re.compile(r"(?im)^[ \t#*]*(?:SYNOPSIS|LIST OF DATES)\b"),
    "questions": re.compile(r"(?im)^[ \t#*]*QUESTIONS? OF LAW\b"),
    "facts": re.compile(r"(?im)^[ \t#*]*STATEMENT OF FACTS\b"),
    "showeth": re.compile(r"(?im)^[ \t#*]*MOST RESPECTFULLY\b"),
    "prayer": re.compile(r"(?im)^[ \t#*]*PRAYER\b"),
    "verification": re.compile(r"(?im)^[ \t#*]*(?:VERIFICATION|AFFIDAVIT)\b"),
}
_DRAFT_SHAPE_MIN_KINDS = 3
_CITATION_APPENDIX_HARD_CAP = 30_000


def _draft_shape_kinds(text: str) -> list[str]:
    return [k for k, rx in _DRAFT_SHAPE_KINDS.items() if rx.search(text)]


def _is_draft_shaped(text: str) -> bool:
    """True when a citation agent's content reads as a pleading, not a list:
    three or more distinct pleading-marker kinds. The length backstop fires
    only past 30K chars, far above any plausible citation list, and logs."""
    if not text:
        return False
    kinds = _draft_shape_kinds(text)
    if len(kinds) >= _DRAFT_SHAPE_MIN_KINDS:
        return True
    if len(text) > _CITATION_APPENDIX_HARD_CAP:
        log.warning("Citation appendix: content over the 30K backstop treated as draft-shaped",
                    chars=len(text), kinds=kinds)
        return True
    return False


def _has_citable_identity(src) -> bool:
    """True when a source carries something a reader can cite or open.

    A judgment has a PDF link, a court, or at least a case-name title
    ("X v. Y"); a statute has a section or an act. A source with none of
    these is a label, not a citation: Scenario attaches one titled
    "AI-Generated Legal Analysis" when web grounding returns no pages, and
    rendering it printed that label as a bullet under "## Additional Analysis"
    in a lawyer-reported answer (2026-09-17).
    """
    if any(getattr(src, f, None) for f in
           ("doc_link", "court_name", "section_number", "act_name")):
        return True
    title = getattr(src, "title", None) or ""
    return bool(re.search(r"\s(?:v\.?|vs\.?|versus)\s", title, re.I))


def _sources_as_citation_list(result, sources=None) -> str:
    """Render an agent's structured sources (or the given subset) as a
    citation list."""
    lines = []
    seen = set()
    if sources is None:
        sources = getattr(result, "sources", None) or []
    for src in sources:
        title = (getattr(src, "title", None) or "").strip()
        if not title or title.lower() in seen or not _has_citable_identity(src):
            continue
        seen.add(title.lower())
        bits = [title]
        court = getattr(src, "court_name", None)
        year = getattr(src, "year", None)
        if court:
            bits.append(str(court))
        if year:
            bits.append(str(year))
        line = ", ".join(bits)
        link = getattr(src, "doc_link", None)
        if link:
            line += f" ([Judgment PDF]({link}))"
        lines.append(f"- {line}")
    return "\n".join(lines)


def _citation_appendix_text(name: str, result) -> str:
    """The text to place under '### <AGENT> CITATIONS:' - never a draft."""
    content = (getattr(result, "content", None) or "").strip()
    if content and not _is_draft_shaped(content):
        return content
    rendered = _sources_as_citation_list(result)
    if content:
        log.warning(
            "Citation appendix: agent content was draft-shaped; using structured sources instead",
            agent=name, content_chars=len(content), sources=len(getattr(result, "sources", None) or []),
        )
    return rendered


# ---------------------------------------------------------------------------
# Supporting-block filtering for the case-lookup append path.
#
# When the primary agent is a case lookup (Judgment / SCI_Judgment) synthesis
# appends supporting agents verbatim rather than merging, to protect the
# mandated headings and the clickable PDF-link block (see the branch in
# orchestrator_synthesize_node). Measured 2026-09-16 on the dev box: that made
# 53-68% of four probe answers appended material — a statute agent repeating
# the provision the user was shown in the PREVIOUS turn, and a second judgment
# agent's entire essay carrying its own duplicate "Landmark Case Law" list.
#
# These helpers keep only what the primary (and the previous turn) does not
# already have, block by block, and reduce a judgment supporter to the cases
# it actually adds. Everything here is deterministic string work — no extra
# LLM call on a path whose whole purpose is to avoid one.
# ---------------------------------------------------------------------------

# "(2022) 7 SCC 124", "2022 INSC 326", "AIR 1973 SC 1461", "(2019) 1 SCR 991",
# "2022 SCC OnLine SC 1061", "2026:JHHC:16661".
_CITATION_RE = re.compile(
    r"\(?\d{4}\)?\s*(?:\d+\s*)?(?:SCC\s+OnLine\s+\w+|SCC|SCR|INSC|AIR\s+\w+|"
    r"ALL\s+ER|Bom\s*CR|Cri\s*LJ)\s*\d+|\d{4}:[A-Z]{2,6}:\d+",
    re.I,
)

# "Section 420 of the Indian Penal Code, 1860", "Section 318(4) BNS",
# "s. 138 NI Act", "Article 226". Captured as a normalised (label, number) pair
# so "Section 420 IPC" and "Section 420 of the Indian Penal Code" match.
_PROVISION_RE = re.compile(
    r"\b(section|sections|sec\.?|s\.|article|art\.?|order|rule)\s*"
    r"(\d+[A-Za-z]?(?:\(\d+\))?(?:\([a-z]\))?)",
    re.I,
)

# A supporting agent's content that is mostly one of these is a full essay
# rather than the handful of extra citations the primary is missing.
_SUPPORTING_BLOCK_SPLIT_RE = re.compile(r"\n(?=#{1,3}\s+\S)")

# A line whose only visible text is a domain name, bare or as a link label:
# "- casemine.com", "* [scribd.com](https://…)". The URL scrubber keeps link
# labels, so these reach the user as a list of bare domains.
_DOMAIN_ONLY_LINE_RE = re.compile(
    r"^\s*(?:[-*•+]|\d+[.)])?\s*[*_]*\[?\s*(?:www\.)?(?:[a-z0-9-]+\.)+[a-z]{2,}(?:/\S*)?\s*\]?"
    r"(?:\(\s*https?://[^)]*\))?[*_]*\s*$",
    re.I,
)
_SOURCE_LABEL_LINE_RE = re.compile(
    r"^\s*[#*_\s]*(?:web\s+)?(?:sources?|references?)\s*:?[*_\s]*$", re.I)


def _strip_link_only_lines(text: str) -> str:
    """Drop domain-only lines, then any "Sources:" label left with nothing under it."""
    lines = [l for l in text.splitlines() if not _DOMAIN_ONLY_LINE_RE.match(l)]
    out: list[str] = []
    for i, line in enumerate(lines):
        if _SOURCE_LABEL_LINE_RE.match(line):
            rest = next((l for l in lines[i + 1:] if l.strip()), "")
            if not rest or rest.lstrip().startswith(("#", "---")):
                continue
        out.append(line)
    return "\n".join(out).strip()


def _citation_keys(text: str) -> set[str]:
    """Normalised reporter citations found in `text`."""
    if not text:
        return set()
    return {re.sub(r"[\s().]+", "", m.group(0)).lower()
            for m in _CITATION_RE.finditer(text)}


def _provision_keys(text: str) -> set[str]:
    """Normalised statutory anchors ("section420", "article226") in `text`."""
    if not text:
        return set()
    out = set()
    for m in _PROVISION_RE.finditer(text):
        label = m.group(1).lower().rstrip(".")
        label = {"sections": "section", "sec": "section", "s": "section",
                 "art": "article"}.get(label, label)
        out.add(f"{label}{m.group(2).lower().replace(' ', '')}")
    return out


def _case_name_keys(text: str) -> set[str]:
    """Party-name keys for cases cited as "X v. Y" / "X vs Y"."""
    if not text:
        return set()
    out = set()
    for m in re.finditer(r"([A-Z][\w.&'-]*(?:\s+[A-Z][\w.&'-]*){0,4})\s+"
                         r"v(?:s?\.?|ersus)\s+([A-Z][\w.&'-]*(?:\s+[A-Z][\w.&'-]*){0,4})",
                         text):
        a = re.sub(r"\W+", "", m.group(1)).lower()[:24]
        b = re.sub(r"\W+", "", m.group(2)).lower()[:24]
        if len(a) > 2 and len(b) > 2:
            out.add(f"{a}|{b}")
    return out


def _known_keys(*texts: str) -> tuple[set[str], set[str], set[str]]:
    """(citations, provisions, case names) already covered by `texts`."""
    cites: set[str] = set()
    provs: set[str] = set()
    names: set[str] = set()
    for t in texts:
        if not t:
            continue
        cites |= _citation_keys(t)
        provs |= _provision_keys(t)
        names |= _case_name_keys(t)
    return cites, provs, names


# "X vs Y", "X vs. Y", "X versus Y", "X v. Y" (the bare "v." must sit between
# two party-looking words, so "Chapter V. of" is not read as a case).
_QUERY_VS_RE = re.compile(r"(?i:\b(?:vs\.?|versus)\b)|(?<=[A-Za-z.])\s+v\.(?=\s+[A-Z])")
# Words around a party name that never identify it.
_PARTY_NOISE = frozenset({
    "and", "anr", "another", "ors", "others", "other", "the", "of", "mr", "mrs",
    "ms", "smt", "shri", "sri", "dr", "etc", "judgment", "judgement", "case",
    "provide", "give", "me", "in", "re", "for", "with", "about", "summary",
})
# The right-hand party ends where a citation, year or punctuation begins.
_PARTY_END_RE = re.compile(
    r"[,(\[;:]|\b(?:19|20)\d{2}\b|\b(?:AIR|SCC|SCR|INSC|All\s?LJ|ALJ|LJ|LR|LT|Cri\s?LJ)\b",
    re.IGNORECASE)


def _query_case_tokens(query: str) -> tuple[set[str], set[str]] | None:
    """(left-party tokens, right-party tokens) of the case a query names,
    or None when the query names no case."""
    if not query:
        return None
    m = _QUERY_VS_RE.search(query)
    if not m:
        return None
    left_words = re.findall(r"[A-Za-z][\w'&.-]*", query[:m.start()])[-5:]
    right_text = _PARTY_END_RE.split(query[m.end():], maxsplit=1)[0]
    right_words = re.findall(r"[A-Za-z][\w'&.-]*", right_text)[:5]

    def _clean(words):
        out = set()
        for w in words:
            w = re.sub(r"\W+", "", w).lower()
            if len(w) > 2 and w not in _PARTY_NOISE:
                out.add(w)
        return out

    left, right = _clean(left_words), _clean(right_words)
    return (left, right) if left and right else None


# "Prithi Nath Singh and Others v. Suraj Ahir": `_case_name_keys` reads the
# capitalised run right before "v.", which is "Others", so the agent's own
# answer about the queried case did not count as discussing it (2026-11-17).
_PARTY_SUFFIX_BEFORE_V_RE = re.compile(
    r"\s*(?:,\s*|\s+)(?:(?:and|&)\s+(?:others|ors|anr|another|connected\s+matters)\.?|etc\.?"
    r"|\((?:d|dead|deceased)\)(?:\s+(?:by|thr\.?|through)\s+(?:his\s+|her\s+|their\s+)?(?:lrs?|legal\s+\w+)\.?)?)"
    r"(?=\s+v\.\s)",
    re.IGNORECASE)


def _drop_party_suffixes(text: str) -> str:
    return _PARTY_SUFFIX_BEFORE_V_RE.sub("", text or "")


def _holds_queried_case(result, case: tuple[set[str], set[str]]) -> bool:
    """One of the agent's retrieved records IS the queried case: its title
    names a party word from each side (either way round)."""
    left, right = case
    for src in (getattr(result, "sources", None) or []):
        title = getattr(src, "parties", None) or getattr(src, "title", None) or ""
        words = set(_words(title).split())
        if not words:
            continue
        if (left & words and right & words):
            return True
    return False


def _mentions_case(text: str, case: tuple[set[str], set[str]]) -> bool:
    """True when `text` cites a case whose parties match the queried one
    (either way round, so an appeal with the parties reversed counts)."""
    if not text:
        return False
    left, right = case
    for key in _case_name_keys(_drop_party_suffixes(_vs_to_v(text))):
        a, b = key.split("|", 1)
        if any(t in a for t in left) and any(t in b for t in right):
            return True
        if any(t in b for t in left) and any(t in a for t in right):
            return True
    return False


# Reporters that publish High Court decisions (not SCC / SCR / INSC / AIR SC).
_HC_REPORTER_RE = re.compile(
    r"\b(?:All\s?LJ|ALJ|AWC|ACC|ACrR|Bom\s?(?:LR|CR)|BLR|Mad\s?LJ|MLJ|Guj\s?(?:LR|LH)|GLR|"
    r"Kant\s?LJ|KLJ|Ker\s?LT|KLT|Cal\s?LT|CLT|CWN|DLT|DRJ|PLR|RLW|MPLJ|MPHT|Ori\s?LR|OLR|"
    r"PLJR|ALD|ILR|AIR\s+\d{4}\s+(?:All|Bom|Cal|Mad|Del|Ker|Kant|Kar|Guj|Pat|Raj|MP|P&H|"
    r"AP|HP|Gau|J&K|Chh|Jhar|Utr|Sikkim|Tri|Megh|Mani|Ori))\b",
    re.IGNORECASE)
_SC_REPORTER_RE = re.compile(
    r"\b(?:SCC|SCR|INSC|SCALE|SCJ|Supp\s+SCC|AIR\s+\d{4}\s+SC|JT\s+\(?\d{4})\b|supreme\s+court",
    re.IGNORECASE)


def _prefer_high_court_agent_for_hc_citation(
    query: str, task: str, tasks_planned: list[str],
) -> tuple[str, list[str], bool]:
    """A named case cited from a High Court reporter is a High Court lookup.

    "Provide a judgment of Vinay Kumar vs Omprakash All LJ 1980" was planned
    as Judgment + SCI_Judgment. The Supreme Court agent cannot hold an
    Allahabad Law Journal case; it searched the party names and the year and
    appended 140 unrelated judgments (prod, 2026-09-22). When the query names
    a case with a High Court reporter citation, a year, and no Supreme Court
    marker, SCI_Judgment leaves the plan and Judgment is the primary. Only
    narrows a plan the LLM planner made; never empties it.
    """
    if task not in ("Judgment", "SCI_Judgment"):
        return task, tasks_planned, False
    if "SCI_Judgment" not in tasks_planned or "Judgment" not in tasks_planned:
        return task, tasks_planned, False
    q = query or ""
    if not (_QUERY_VS_RE.search(q) and re.search(r"\b(?:19|20)\d{2}\b", q)
            and _HC_REPORTER_RE.search(q) and not _SC_REPORTER_RE.search(q)):
        return task, tasks_planned, False
    return "Judgment", [a for a in tasks_planned if a != "SCI_Judgment"], True


# A court named in the query ("Bombay High Court", "HC", "Delhi HC").
_HC_MARKER_RE = re.compile(r"\bhigh\s+court\b|\bHC\b|\bhigh\s+courts\b", re.IGNORECASE)


def _add_supreme_court_agent_for_named_case(
    query: str, task: str, tasks_planned: list[str],
) -> tuple[str, list[str], bool]:
    """A named case asked without a court is looked up in BOTH judgment
    indexes.

    "Devidas Ramachandra Tuljapurkar v. State of Maharashtra pdf" was planned
    as Judgment alone (local run 2026-11-17): the High Court index has not held
    Supreme Court judgments since 2026-10-23, so the agent answered from web
    search with no PDF while the Supreme Court index holds the judgment. The
    Supreme Court agent's case-name gate costs one or two index lookups when
    the parties are not there, so adding it is cheap for High Court cases.
    Not added when the query names a High Court or cites a High Court
    reporter (see `_prefer_high_court_agent_for_hc_citation`)."""
    if task != "Judgment" or "SCI_Judgment" in tasks_planned:
        return task, tasks_planned, False
    q = query or ""
    if _query_case_tokens(q) is None or _HC_MARKER_RE.search(q) or _HC_REPORTER_RE.search(q):
        return task, tasks_planned, False
    return task, tasks_planned + ["SCI_Judgment"], True


def _filter_supporting_blocks(
    content: str,
    known_cites: set[str],
    known_provs: set[str],
    known_names: set[str],
    primary_tokens: set[str],
) -> tuple[str, list[str]]:
    """Keep only the blocks of `content` that add something new.

    A block (a heading and its body, or the lead paragraph) is dropped when
    every citation, provision and case name it mentions is already known AND
    its prose adds fewer than `_BLOCK_MIN_UNIQUE_TOKENS` unique tokens over
    the primary. A block that names a case or provision the primary lacks is
    kept whole, so its reasoning and links survive.

    Returns (kept_text, dropped_headings).
    """
    blocks = [b for b in _SUPPORTING_BLOCK_SPLIT_RE.split(content) if b.strip()]
    kept: list[str] = []
    dropped: list[str] = []
    for block in blocks:
        # A label-only block ("## Statutory Provisions Referenced" with its
        # body in the next block) is dropped without comment: the append
        # branch prepends its own heading, so keeping this one would print
        # the same label twice.
        _body_lines = [l for l in block.strip().splitlines()[1:] if l.strip()]
        if block.strip().startswith("#") and not _body_lines:
            continue
        b_cites = _citation_keys(block)
        b_provs = _provision_keys(block)
        b_names = _case_name_keys(block)
        new_anchors = ((b_cites - known_cites) | (b_provs - known_provs)
                       | (b_names - known_names))
        unique_tokens = _content_token_set(block) - primary_tokens
        heading = block.strip().splitlines()[0].strip()[:70]
        if not new_anchors and len(unique_tokens) < _BLOCK_MIN_UNIQUE_TOKENS:
            dropped.append(heading)
            continue
        kept.append(block.rstrip())
        # A kept block's own anchors become known, so a later block that only
        # repeats them is dropped too (self-dedup within one supporter).
        known_cites |= b_cites
        known_provs |= b_provs
        known_names |= b_names
    return "\n\n".join(kept).strip(), dropped


def _vs_to_v(text: str) -> str:
    """"X VS Y" / "X vs. Y" -> "X v. Y", the form `_case_name_keys` reads."""
    return re.sub(r"\b(?:vs|versus)\b\.?", "v.", text or "", flags=re.IGNORECASE)


def _words(text: str) -> str:
    """Lower-case, punctuation collapsed to single spaces, padded, so a party
    name can be looked up whole: " state of u p " never matches "u p" alone."""
    return " " + re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip() + " "


def _title_parties(title: str) -> list[str]:
    """["state of u p", "vinay kumar jain"] from "STATE OF U.P. VS VINAY KUMAR JAIN"."""
    parts = _QUERY_VS_RE.split(title, maxsplit=1)
    return [p.strip() for p in (_words(x) for x in parts) if p.strip()]


def _discussed_sources(result) -> list:
    """The agent's sources that its own text mentions: by PDF link, by
    "X v. Y" party-name key, or by both party names appearing whole."""
    content = getattr(result, "content", None) or ""
    if not content.strip():
        return []
    content_names = _case_name_keys(_vs_to_v(content))
    content_words = _words(content)
    out = []
    for src in (getattr(result, "sources", None) or []):
        link = getattr(src, "doc_link", None)
        if link and link in content:
            out.append(src)
            continue
        title = (getattr(src, "title", None) or "").strip()
        if not title:
            continue
        if _case_name_keys(_vs_to_v(title)) & content_names:
            out.append(src)
            continue
        parties = _title_parties(title)
        if (len(parties) == 2 and min(len(p) for p in parties) >= 3
                and max(len(p) for p in parties) >= 6
                and all(f" {p} " in content_words for p in parties)):
            out.append(src)
    return out


def _new_source_citations(result, known_cites: set[str], known_names: set[str]) -> str:
    """This agent's citable sources, minus the ones already cited, at most
    `_SUPPORTING_CITATIONS_MAX` of them.

    Used when a supporter's prose is redundant or over-long: the prose goes,
    but a judgment the primary never mentioned still reaches the user with
    its court, year and PDF link intact. For a ReAct agent only the cases its
    own text discussed qualify; raw search hits never do. Label-only sources
    are already excluded by `_sources_as_citation_list`, so an agent with
    nothing citable returns "" and the caller drops its heading.
    """
    sources = getattr(result, "sources", None) or []
    if getattr(result, "agent_name", "") in _RAW_HIT_SOURCE_AGENTS:
        sources = _discussed_sources(result)
    if not sources:
        return ""
    lines = []
    for line in _sources_as_citation_list(result, sources).splitlines():
        if not line.strip():
            continue
        if (_citation_keys(line) & known_cites) or (_case_name_keys(_vs_to_v(line)) & known_names):
            continue
        lines.append(line)
        if len(lines) >= _SUPPORTING_CITATIONS_MAX:
            break
    return "\n".join(lines)


# A block with no new case / provision anchor must clear this many unique
# tokens to survive. Sized so a short transitional paragraph is dropped while
# a genuine piece of analysis the primary lacks is kept.
_BLOCK_MIN_UNIQUE_TOKENS = 40

# Hard ceiling on what any single supporting agent may append to a case-lookup
# answer. Past this the supporter is not "the citations the primary missed",
# it is a second essay — reduce it to its citation list. The four probe cases
# appended 8.1k-12.0k chars each; a real gap-filling block is a few hundred.
_SUPPORTING_APPEND_MAX_CHARS = 2_500

# A supporter reduced to its citation list shows at most this many cases.
_SUPPORTING_CITATIONS_MAX = 5

# ReAct agents record every hit of every tool call as a source, so their
# source list is a search history, not a reading list. Only the cases their
# own text discussed may be listed. A Supreme Court supporter that searched
# two party names and the year 1980 appended 140 unrelated judgments under
# "Related Supreme Court Authority" (prod, 2026-09-22).
_RAW_HIT_SOURCE_AGENTS = frozenset({"SCI_Judgment", "GST_Judgment", "Tribunal_Judgment"})


def _serialize_sources(result: AgentResult) -> list[dict]:
    """Serialize an agent result's sources into dicts.

    A ReAct agent's sources are every hit of every search it ran, so only the
    ones its own answer discusses are listed, and none when it discusses
    none of them. The sources panel otherwise showed unrelated namesakes
    ("Kapil Kumar v. Kudrat Ali" under CBI v. Kapil Wadhawan, report
    2026-09-29). An earlier fallback listed the first five hits when none
    was discussed; that is exactly the namesake case (five "Standard
    Chartered Bank" judgments under Standard Chartered Bank v. V. Noble
    Kumar, report 2026-10-07), so it is gone.
    """
    if not result.sources:
        return []

    sources = result.sources
    if getattr(result, "agent_name", "") in _RAW_HIT_SOURCE_AGENTS:
        sources = _discussed_sources(result)

    serialized = []
    for s in sources:
        d = {
            "source_type": s.source_type,
            "title": s.title,
            "content": s.content,
            "doc_link": s.doc_link,
            "file_name": s.file_name,
            "agent_name": s.agent_name or result.agent_name,
            "relevance_score": s.relevance_score,
        }
        # Add type-specific fields only when populated
        for field_name in [
            "court_name", "year", "petitioner_names", "respondent_names",
            "keywords", "acts_or_sections_invoked",
            "case_no", "judgment_date", "bench", "judgment_by",
            "pdf_links", "parties", "db_id",
            "state_ut", "brief_of_order", "ar_order_no_date",
            "section_number", "act_name",
            "template_type",
            "web_url", "web_title",
        ]:
            val = getattr(s, field_name, None)
            if val is not None and val != "" and val != []:
                d[field_name] = val
        serialized.append(d)
    return serialized


# --- Draft Citation Helpers ---

async def _inject_citations_into_draft(
    query: str, draft: str, citations_text: str, user_language: str = "en",
) -> tuple[str, int]:
    """Preserve full draft and inject real citations from ALL agents.

    Uses Gemini 2.5 Flash for fast citation injection.
    Returns: (enriched_content, tokens_consumed)
    """
    with log_time(log, "Draft citation injection"):
        llm = get_drafting_llm()
        prompt = ChatPromptTemplate.from_template(
            localize_prompt(DRAFT_SYNTHESIS_PROMPT, user_language)
        )
        chain = prompt | llm

        from core.streaming import stream_chain_response
        response = await stream_chain_response(chain, {
            "query": query,
            "draft": draft,
            "citations": citations_text,
        }, timeout=180)  # Citation injection on full draft needs more time

    from core.token_tracker import record as _record_tokens
    tokens = _record_tokens("Orchestrator", "inject_citations", response)
    log.info("Citation injection completed",
             draft_len=len(draft), enriched_len=len(response.text),
             tokens=tokens)
    return response.text, tokens


async def _auto_cite_draft(
    query: str, draft: str, response_instructions: str = "", user_language: str = "en",
) -> tuple[str, int]:
    """Add AI-generated citations when no database agents provided results.

    Uses Gemini 2.5 Flash for fast auto-citation.
    Returns: (enriched_content, tokens_consumed)
    """
    with log_time(log, "Draft auto-citation"):
        llm = get_drafting_llm()
        prompt = ChatPromptTemplate.from_template(
            localize_prompt(DRAFT_CITATION_PROMPT, user_language)
        )
        chain = prompt | llm

        instructions_text = ""
        if response_instructions:
            instructions_text = f"User's format preferences: {response_instructions}"

        from core.streaming import stream_chain_response
        response = await stream_chain_response(chain, {
            "query": query,
            "draft": draft,
            "response_instructions": instructions_text,
        }, timeout=180)  # Auto-citation on full draft needs more time

    from core.token_tracker import record as _record_tokens
    tokens = _record_tokens("Orchestrator", "auto_cite", response)
    log.info("Auto-citation completed",
             draft_len=len(draft), enriched_len=len(response.text),
             tokens=tokens)
    return response.text, tokens
