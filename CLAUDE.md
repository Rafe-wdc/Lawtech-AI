# Lawtech-AI

Legal AI backend powered by FastAPI, LangGraph, LangChain, and multiple LLM providers.

## Project Overview

This is a **Legal AI API** that provides intelligent legal assistance including:
- Legal document Q&A (Judgments, Legislation, Drafts, New Acts)
- Scenario-based legal analysis with web search grounding
- PDF upload and processing with vector storage
- Legal concept explanations
- Legal drafting assistance with per-section generation and continuation

## Tech Stack

- **Framework**: FastAPI (Python), runs on port 5000 via uvicorn
- **Agent Orchestration**: LangGraph multi-agent system with 11 agents
- **LLM Orchestration**: LangChain
- **LLM Providers**: OpenAI (GPT-4o for orchestration/metadata), Google GenAI (Gemini 2.5 Flash/Pro for generation), Google Search grounding for web fallback
- **Vector Store**: ChromaDB with HuggingFace embeddings (BGE-large-en-v1.5, all-MiniLM-L6-v2)
- **PDF Processing**: PyMuPDF (fitz), with Gemini Vision fallback for scanned PDFs
- **Storage**: AWS S3 (lawttorney bucket, ap-south-1) for judgment PDFs, SQLite for chat history
- **Search**: Elasticsearch for legal document retrieval

## Project Structure

```
├── core/
│   ├── gateway.py           # FastAPI app, SSE streaming, all API endpoints
│   ├── graph.py             # LangGraph graph definition and compilation
│   ├── state.py             # Shared state schema (LegalAgentState)
│   ├── settings.py          # All configuration, env vars, model IDs
│   ├── clients.py           # LLM client singletons (GPT-4o, Gemini, ES)
│   ├── chat_store.py        # SQLite chat history store
│   ├── agent_fallback.py    # Query rewrite + web search fallback utilities
│   └── logger.py            # Structured logging setup
├── agents/
│   ├── guardrail.py         # Input/output guardrail agents
│   ├── memory.py            # Chat history + query rewriting agent
│   ├── orchestrator.py      # Task planning + result synthesis agent
│   ├── legislation.py       # Legislation search agent (ES)
│   ├── judgment.py          # High Court judgment search agent (ES + S3)
│   ├── sci_judgment.py      # Supreme Court judgment search agent (ES + S3)
│   ├── newacts.py           # New acts search agent (ES)
│   ├── drafting.py          # Legal document drafting agent (per-section)
│   ├── scenario.py          # Scenario analysis agent (web grounded)
│   ├── constitution_maxim.py # Constitution + Maxim + Legal Concepts agent
│   └── document.py          # PDF upload/chat agent
├── tools/shared/            # @tool functions used by agents
│   ├── elasticsearch_tools.py
│   ├── vectordb_tools.py
│   ├── llm_tools.py
│   ├── storage_tools.py
│   ├── guardrail_tools.py
│   ├── memory_tools.py
│   ├── orchestrator_tools.py
│   ├── scenario_tools.py
│   ├── document_tools.py
│   └── judgment_search.py   # Smart judgment search with metadata extraction
├── config/
│   └── prompts.py           # All system prompts
├── tests/                   # Test suites and evaluation scripts
├── services/                # Embedding service for remote deployment
├── frontend.html            # Built-in test UI
└── requirements.txt         # Python dependencies
```

## Environment Variables

Required in `.env`:
- `OPENAI_API_KEY` - OpenAI API key (GPT-4o, GPT-4o-mini)
- `GOOGLE_API_KEY` - Google API key (Gemini models + Search grounding)

Optional:
- `ES_URL` - OpenSearch/ES URL (default: `http://139.84.219.174:9200`). Falls back to `ELASTICSEARCH_URL`.
- `ES_USER` - OpenSearch/ES username (required for AWS OpenSearch)
- `ES_PASSWORD` - OpenSearch/ES password (required for AWS OpenSearch)
- `EMBEDDING_SERVICE_URL` - Remote embedding service URL
- `LOG_LEVEL` - Logging level (default: DEBUG)

## Commands

```bash
# Install dependencies
pip install -r requirements.txt

# Run the server
python -m uvicorn core.gateway:app --host 0.0.0.0 --port 5000

# Run with auto-reload (development)
python -m uvicorn core.gateway:app --host 0.0.0.0 --port 5000 --reload

# Run tests
python tests/test_agents.py --concurrency 3
python tests/evaluate_agents.py
```

## API Routes

All routes are prefixed with `/pyapi`:
- `POST /pyapi/search` - Batch mode legal Q&A
- `POST /pyapi/search/stream` - Streaming legal Q&A (Server-Sent Events)
- `POST /pyapi/chat` - Unified chat endpoint (SSE streaming + inline file uploads, 30 files, 1GB/file)
- `DELETE /pyapi/delete_vectordb/{unique_string}` - Delete PDF collections
- `POST /pyapi/feedback` - Submit feedback
- `GET /pyapi/health` - Health check
- `GET /` - Frontend UI

## Deployment Topology — read before smoking "prod"

There are **two separate** lawttorney HTTPS surfaces. Smoke against
the wrong one and your verification is meaningless.

| Host | Backend IP | nginx | Source of code | Notes |
|---|---|---|---|---|
| `api.lawttorney.com` | `52.66.246.103` (AWS, ap-south-1) | 1.24.0 | **`deploy-prod.yml` workflow_dispatch from this repo** | **This is the box we own.** All commits on `main` ship here. Health: `https://api.lawttorney.com/pyapi/health`. SSH'd via `secrets.SSH_PRIVATE_KEY_PROD`. systemd unit: `lawttorney-v2.service`. App dir: `/root/Lawtech-AI`. |
| `tool.lawttorney.com` | `185.38.109.20*` (separate infra, unknown provenance) | 1.18.0 | NOT this repo | Different machine entirely — different CPU/disk/uptime/nginx version. Our `deploy-prod.yml` does NOT touch this. End users may hit it; smokes against it do not validate our deploys. Treat as out-of-scope unless you have explicit ops context. |

Practical rules:

1. **Smoke prod against `https://api.lawttorney.com/pyapi/*`** — NOT
   `tool.lawttorney.com/pyapiv2/*`. Both URLs return JSON that *looks*
   identical (same Pydantic models, same agent schemas) but they're
   served by different machines that may have drifted.
2. **The health endpoint is the canonical "did our deploy land?" check**.
   Compare `uptime_seconds` before and after CI's deploy completes.
   `api.lawttorney.com` uptime increments on every `deploy-prod.yml`
   run; `tool.lawttorney.com` uptime does its own thing.
3. **Dev URL is `https://test.lawttorney.com`** (Vultr, `64.176.97.182`,
   `deploy.yml`). Its nginx currently returns the frontend SPA on
   `/pyapi*` and `/pyapiv2*` paths, so external API smokes against
   dev are blocked at the proxy. To smoke dev, run from `localhost:5000`
   on the box (or fix the nginx route).
4. **If a smoke fails on one URL and passes on the other**, you're not
   looking at a code bug — you're looking at the topology gap. Resolve
   the topology question first.

History note: prior to 2026-06-14, internal lore (older docs, smoke
scripts in `tests/`) routinely used `tool.lawttorney.com/pyapiv2/*` as
"prod". That was misleading — the deploy pipeline always pointed at
`api.lawttorney.com`. The smokes happened to look right because both
backends ran similar (but not identical) code. Don't perpetuate the
mistake.

## Task Types

The orchestrator classifies queries into tasks:
- **Drafting** - Legal document drafting (per-section generation with Gemini Flash)
- **Legislation** - Legislation lookup (Elasticsearch)
- **Judgment** - Court judgment search (ES + S3 PDF links)
- **SCI_Judgment** - Supreme Court judgment search
- **Newacts** - New acts/amendments (BNS, BNSS, BSA)
- **Scenario** - Scenario-based analysis (Gemini + Google Search grounding)
- **Constitution** - Constitutional provisions
- **Maxim** - Legal maxims and doctrines
- **Legal_Concepts** - General legal concepts (web-grounded)
- **Non_legal** - Non-legal query detection
- **Other** - Fallback

## User intent layer (canonical, always on)

The orchestrator extracts a typed `config.intent.UserIntent` per request via
a single Gemini Flash Lite call (`_extract_user_intent` in
`agents/orchestrator.py`). The intent flows through `state["user_intent"]`
and drives every downstream decision:

- **Synthesis-template picker** reads `intent.wants_table` (no regex).
- **Pass-through guard** bypasses when `intent.format_explicit` or
  `intent.language_explicit and intent.language != "en"`.
- **`state["user_language"]`** is overridden from `intent.language` when the
  user explicitly named a target language (e.g. "Section 131 in Hindi"
  typed in Latin script — langdetect says English, but the extractor catches
  the directive). All domain agents pick up the right language.
- **Domain-agent system prompts** receive an appended `## USER DIRECTIVES`
  block from `core.language._format_intent_directives` covering
  `response_depth` ("brief" / "detailed") and `additional_instructions`.
  Format and language live in their own layers (synth picker + localize_prompt).

The legacy `_TABLE_INTENT_RE` regex, `_wants_table_format`,
`_analyze_and_normalize_query`, `QUERY_NORMALIZE_PROMPT`, and the
`INTENT_EXTRACTOR_V2` env flag were removed in Phase 4 (2026-06-13). The
free-form `response_instructions: str` field is still used as a synthesis
prompt-template variable; `_legacy_response_instructions(intent)` projects
the typed intent into that string. See
`docs/intent_layer_implementation_plan.md`.

## Drafting invariants (do not regress)

The Drafting pipeline was simplified on 2026-06-28 (see
`docs/drafting_simplification_plan.md`) and further simplified on 2026-07-02
(the case-fact bullet-extraction middleman was removed — see the memory
project doc `project_drafting_raw_source_2026_07_02.md`). It is now a
raw-source / dispatcher-pick flow with no enums, no skeletons, no
doc-type classifier, no mandatory-section injection, and no case-fact
extraction. Per-section fan-out IS implemented (commit 03014fe) behind a
judge call that decides single-pass vs per-section. Before touching
`agents/drafting.py`, `agents/orchestrator.py`, `core/self_refine.py`, or
`config/prompts.py`, know these invariants:

1. **Reference draft must come from ES first; web only on rejection.** The
   pipeline runs an ES `match` on the `drafting` index (size 100) →
   `_pick_reference_source` (single Gemini Flash Lite call) picks the best file
   path OR returns the literal string `'none'` → if a path is picked, an ES
   term query on `source.keyword` fetches the full template content; if
   `'none'` (or empty corpus, or fetch miss), `_acquire_reference_via_web`
   fires `core.agent_fallback.web_search_fallback` with
   `DRAFTING_WEB_FALLBACK_PROMPT` to synthesize a reference draft from the
   open web. Do NOT short-circuit to web search for any other reason.
2. **Scope critic + self-refine must run before final return.** After
   generation, `core.self_refine.self_refine` audits the draft against the
   typed `UserIntent` and refines on violations. CRITIQUE_PROMPT covers
   drafting-specific categories (placeholder_marker, orphan_citation_tail,
   forbidden_statute_pair, cause_title_collapsed, paragraph_numbering_break,
   prayer_relief_mismatch, canonical_example_substitution, etc.). Do NOT add
   per-rule regex/threshold checks anywhere — extend CRITIQUE_PROMPT instead.

   **EXCEPTION (2026-09-02, extended 2026-11-11) — three failures are
   checked outside the critic.** All three were measured slipping past it:

   - **Off-target language.** 4 of 42 regional drafts came back wholly or
     largely in English despite a regional request, two at a script ratio of
     0.00. `core.language.is_off_target_language` gates on script share
     (threshold 0.85; every correct draft in the sample scored ≥0.85, every
     failure ≤0.60). On failure `_generate_draft` regenerates ONCE, and only
     when >150s of request budget remains — a full redraft costs about as
     much as the first pass against a 300s ceiling — otherwise it ships the
     draft behind a warning banner.
   - **Section-plan adherence.** The writer can return fluent text that
     ignores the section list it was given. Observed on Odia: the planner
     produced a correct 8-section bail plan 3/3 runs, and the writer emitted
     "An analysis regarding a regular bail application", dropped Prayer and
     Verification, and invented a "Relevant Legal Provisions" section holding
     the retrieved statutes verbatim in English.
     `_missing_planned_sections` compares planned headings against emitted
     ones and repairs missing sections in pairs, capped and budget-gated.
   - **Added facts (2026-11-11), its own LLM check, not the critic.** Drafts
     stated details the client never gave: an "illiterate" complainant,
     accused "accompanied by their musclemen", a litigant called "the
     Complainant's wife", "aged parents wholly dependent on him", "no child
     was born". On a complaint verified on oath each one is a false
     statement. The NO ADDED ALLEGATIONS prompt rule reduced it without
     stopping it, and the critic, given the source text, passed "filthy
     abuse" and flagged formatting. `core.added_facts.check_added_facts`
     runs after self-refine in `drafting_node`. Flash calls, one per ~8K-char
     part of the draft, list details the client's account does not state;
     two Flash confirm calls must both
     find a detail unsupported. Code, not the model, then takes the words
     out and refuses any correction that adds words of its own. A closing
     note lists what was taken out. It fails closed: on error or a short
     budget the draft ships unchanged and the request is marked unverified.
     `ADDED_FACTS_CHECK=on|shadow|off`.

   **Notes for the lawyer never reach the filed copy (2026-11-12).** The
   warnings and notes a draft carries are for the screen (chat and draft
   panel): "Details taken out", "Please check before filing", "Draft
   incomplete", the language and case-law warnings, and the failed-search
   line. `/pyapi/export` (Word and PDF, Markdown and panel paths) removes
   them via `core/lawyer_notes.py`. A new note must open with a bold lead,
   and that lead must be added to `DRAFT_NOTE_MARKERS`, or it will be
   printed into the document the advocate files.

   The rule above still holds for everything else. The exception exists
   because the critic was observed mis-parsing and defaulting to `passes=True`
   on exactly these drafts, and because bug 1 (the doc-type flip) established
   that a prompt rule alone does not hold — Gemini 2.5 Pro violated
   DRAFTING_SECTION_PAIR_PROMPT rule 2 ("USE THE EXACT HEADING TEXT GIVEN")
   at a higher rate than Flash Lite. Substantive legal critique stays in
   CRITIQUE_PROMPT; structural guarantees that must never fail live in code.
3. **User query AND uploaded source documents flow verbatim into generation.**
   The user's drafting instruction is passed unchanged. The raw extracted
   text of every uploaded PDF/docx (`user_facts`) is passed as the
   `## UPLOADED SOURCE DOCUMENTS` block — no bullet-summary extraction, no
   truncation, no per-file cap. Gemini 2.5 Pro's 2M-token window absorbs it.
   This invariant comes from saved feedback (`feedback_no_mechanical_patterns`,
   `feedback_preserve_user_query`) and is non-negotiable.

   **Uploads longer than one call can carry (14 Dec 2026)** are drafted from
   selected pages, never refused and never cut to their first N characters
   (`core/source_selection.py`; limits in `_call_source_budget`). Each call
   keeps every document's name and reading-status lines, its opening pages,
   small documents whole, and, in each document's share of the room, its
   pages rated most needed for the request (a 0-3 fast-model rating, once
   per draft) and then most like the call's sections (gemini-embedding-001;
   MiniLM cannot match an English brief to a Marathi page), word for word
   and in order, with every left-out run of pages named. Likeness alone
   left the charge sheet's call-record and phone-extraction pages out of
   every call. The "do not guess what the left-out pages say" rule is
   stated once, in the header, which also asks for every specific fact the
   sent pages give; repeated at every gap it made the writer hold back. The
   section planner is told to plan the statement of facts as two or three
   sections (`DRAFTING_OVERSIZE_FACTS_SPLIT=0` turns this off), so the facts
   are written from more of the record: on a 42-point answer key, one facts
   section from about half the pages scored 18-21 against 22-24 for reading
   every page; split, 25-27.5. The draft opens with the `**Drafted from selected pages.**`
   lawyer's note naming the pages no part of it used. Pages are sent or left
   out, never summarised, so this invariant holds for every page sent. Anti-substitution
   discipline (do not swap in canonical example names like Sneha/Priyanka/
   Nashik/Sangamner) lives in the DRAFTING_SYSTEM_PROMPT and
   DRAFTING_SECTION_PAIR_PROMPT anti-substitution paragraphs plus the
   CRITIQUE_PROMPT `canonical_example_substitution` category.
4. **`validate_draft` is bug-fixes only.** It auto-fixes cp1252-misread-as-UTF-8
   mojibake, strips HTML tags, strips leftover `[CITE: ...]` placeholders, and
   removes empty numbered paragraphs. Substantive critique (forbidden statute
   pairs, orphan citation tails, missing procedural sections, prayer-relief
   mismatch, canonical example substitution) lives in
   `core.self_refine.self_refine`. Do NOT add substantive checks to
   `validate_draft`.
5. **No hand-curated taxonomy or skeleton.** The deleted `DOC_TYPES`,
   `SYNTHETIC_SKELETONS`, `GENERIC_COURT_SKELETONS`, `DOC_TYPE_TO_FOOTER_KIND`,
   `DRAFT_OUTLINE_RULES_BY_TYPE`, `_inject_mandatory_sections`,
   `_generate_doctrinal_stance`, `_extract_case_facts`, and
   `_CASE_FACTS_PROMPT` MUST NOT be reintroduced. The reference draft is the
   structural anchor; the user's query shapes scope; the uploaded source
   documents supply the paragraph structure and authoritative facts. If a
   quality regression surfaces, extend the generation prompt or
   CRITIQUE_PROMPT — do NOT add an enum gate or a facts-extraction step.
6. **Per-section fan-out is implemented and threads raw source into every
   pair-call.** `_generate_draft` dispatches to either `_generate_single_pass`
   or `_generate_sectionwise` based on `_judge_fanout`'s decision. The
   sectionwise path walks section pairs (last is solo if odd), each pair
   seeing (a) the document drafted so far via `prior_text`, (b) the raw
   uploaded source documents via `user_facts`. Raw source is threaded into
   EVERY pair-call (not just the first) so any section that walks the source
   paragraph-by-paragraph — para-wise reply, rejoinder denials, counter-
   affidavit response — has direct access to the source's paragraph
   structure and numbering.

   **Opt-in per-section routing** (`DRAFTING_PER_SECTION_CHUNKING=1`,
   off by default): when enabled AND `len(user_facts) > 100_000`, each
   pair calls a Gemini Flash Lite router (`_pick_relevant_chunk_indices`,
   prompt `DRAFTING_CHUNK_ROUTER_PROMPT`) that selects the paragraph
   chunks the pair's sections need. Union of the two sections' picks is
   passed as `user_facts`. Whenever the router fails, returns empty, or
   the blob has <4 chunks, the pair falls back to the raw source —
   preserving the invariant on the fallback path. Language-aware
   budgets: dense Indic scripts tokenise ~2.5 chars/token, so a section
   call carries 1.6M chars of them (2.4M of Latin) and selects pages above
   that; a single-pass draft sends the whole upload up to 2.4M (3.5M Latin)
   and selects above that. The per-call token preflight in
   `_generate_section_pair` uses the same page selection.

Tests live in `tests/test_drafting_simplification.py` (31 unit + 4 e2e);
drafting from selected pages in `tests/test_source_selection.py`.
Run them via:
```bash
pytest tests/test_drafting_simplification.py -v
DRAFTING_SIMPLIFICATION_E2E=1 pytest tests/test_drafting_simplification.py::TestEndToEndSmokes -v
```

## Agent Resilience

All domain agents have a 3-tier fallback:
1. **Primary search** — Elasticsearch/ChromaDB retrieval
2. **Query rewrite + retry** — GPT-4o-mini rewrites query, retries search
3. **Web search fallback** — Gemini 2.5 Flash + Google Search grounding

Shared utilities in `core/agent_fallback.py`.

## Verifier fail-closed discipline (do not regress)

Every verifier layer (self_refine critic, flag_hallucination,
placeholder-drift refiner, injection detectors) MUST fail closed on
transport / parse / timeout / rate-limit errors. Silent-pass defaults
(`Critique(passes=True, confidence=0.0)`) are a P0 bug — they existed
and were removed 2026-09-09 (harness audit finding #4).

Contract:
- On critic exception: return `Critique(passes=False, violations=[
  Violation(field="verifier_unavailable", severity="critical", ...)])`
  — never `passes=True` on error.
- On verifier unavailability: response ships with `x_audit_status="unverified"`
  in the SSE `done` envelope, WARN log with `reason`, in-process counter
  bump.
- `core.audit_status.mark_unverified()` writes into a request-scoped
  holder that `core.chat_runner` reads onto the `done` event. Envelope only —
  do NOT show a user-facing banner (UI decision is Rohit's). The ContextVar
  holds a mutable holder on purpose: LangGraph runs each node with a COPY
  of the request context, so a plain `ContextVar.set` inside a node never
  reaches `chat_runner` (it didn't until 2026-11-12). Any new request-scoped
  flag a node must report back needs the same holder pattern.
- Grep `agent.log` for `self_refine_critic_unavailable`,
  `stream_final_reconciled identical=False`, or a `self_refine_completed
  outcome=unverified_*` line — any hit means regression.
- Live counter surface: `GET /pyapi/health/verifier_stats` returns
  per-`(agent, reason)` counts and a total, resetting on process
  restart.
- Terminal outcomes are one of `AuditOutcome = {skipped, passed,
  refined_and_passed, refined_and_failed, unverified_critic_failed,
  unverified_budget_exhausted}` — logged on the
  `self_refine_completed` INFO/WARN line at every exit path.
- The critic is still Gemini-based; only error handling changed.
  CRITIQUE_PROMPT wording is untouched. Do NOT add regex heuristics to
  replace the critic — violates `feedback_no_mechanical_patterns`.

Regression tests: `tests/test_self_refine_fail_closed.py` (11 tests).

## Streaming = final invariant (do not regress)

Byte-for-byte after layout normalization:
`"".join(streamed_tokens) + flush == _strip_html_from_response(final_response)`.

- Both `_strip_html_from_response` (terminal) and the token-stream
  filter `StreamingHtmlFilter` (per-token) call the shared
  `_normalize_html_layout` helper in `core/chat_runner.py`. Editing one
  transform means editing the other in the same commit.
- Multi-token HTML fragments (e.g. `<b` + `r>`) are buffered by
  `StreamingHtmlFilter` until the closing tag arrives and full line
  context is available (mirrors `core.url_filter.StreamingUrlFilter`).
  Emission happens only at newline boundaries so `<br>` in a
  table row still resolves to a space and `<br>` in prose still resolves
  to a paragraph break.
- Divergence signal: `run_chat_pipeline` logs
  `stream_final_reconciled identical=<bool> reset_emitted=<bool>` on
  EVERY request. Grep for `identical=False` to catch regressions in
  post-stream transforms (self_refine rewrite, guardrail sanitization,
  language enforcement).
- When the stitched-tokens stream diverges from `final_response`,
  chat_runner emits an additive `token_reset` SSE event before the
  `response` event so clients that render tokens live can clear their
  buffer and re-render from the canonical payload. Existing consumers
  already handle `token_reset`; the event contract stays backward-
  compatible.
- Historical reference: memory `project_stream_final_consistency.md`.
  This replaces the lost `reconcile_streamed_answer` guarantee.
- Regression tests: `tests/test_stream_final_consistency.py` (13 tests
  covering BR / HR / table rows / split tags / adversarial `<script>`
  fragments / safety valve).

## Background runs (do not regress)

`BACKGROUND_RUNS=on` moves generation for `/pyapi/chat` and
`/pyapi/search/stream` out of the HTTP request into the runner process
(`workers/run_worker.py`, unit `lawttorney-runner@.service`). Both talk only
through `core/run_store.py` (Postgres; SQLite locally). Operations:
DEPLOYMENT.md "Background runs". Design: `Background_Runs_Implementation_Plan.md`.

- **The endpoints and the runner share one code path.** `/pyapi/chat`'s
  file processing + pipeline is `gateway._chat_request_events`;
  `/pyapi/search/stream`'s is `gateway._search_stream_events`. Change
  behaviour there, never in a copy, or inline and background answers drift.
- **Every runner write is fenced** by its lease token (`append_events`,
  `heartbeat`, `finalize` match `lease_token` and `status='running'`). A new
  write path for the holder must do the same, or a runner whose lease
  expired can corrupt a run another runner now owns.
- **A run saves its turn at most once.** The pipeline passes `run_id` to
  `chat_store.save_turn` (`messages.run_id`, partial unique index). Any new
  save_turn call inside the pipeline must pass `run_id=i.run_id or ""`.
- **One active run per thread** (partial unique index on `runs(thread_id)`).
  It also protects the LangGraph checkpoint, which is keyed by thread. A
  second request on a busy thread gets 409 with `active_run_id`.
- **The outbox row is written in the same transaction as the terminal
  status** (`finalize`, `cancel`, sweeper). Never notify Node from anywhere
  else.
- **Exactly one side saves an answer to Node's chat history.** Node's
  store-history endpoint keeps every call as a new record and deducts tokens
  each time (it does not dedupe). Python sends only finished answers no app
  was showing (`run_outbox.plan_delivery`); the app saves the ones it showed.
  The decision is made before the final events are written and stamped on
  the `done` event as `history_saved_by_server`, so an app replaying a run
  knows whether to call StoreHistory. A new terminal path must call
  `_insert_outbox(..., pending=final)` before appending and pass the events
  through `with_history_flag`.
- **Retry only before output.** LangGraph does not resume a crashed run; the
  sweeper re-queues a run only if it stored nothing but progress events
  (`SAFE_PRE_OUTPUT_TYPES`). A new event type that shows text or causes a
  side effect (files saved, a draft stored) must NOT be added to that set.
- **Replayed events are the stored events.** Each carries `seq`; live and
  reattach use the same "seq > N" read, so nothing is sent twice. Do not
  emit events to a tail that are not in `run_events` (except the front
  door's `thread_id` / `run_id` preface and `: ping` comments).
- **A runner must not freeze silently** (prod froze 17 h on 4-5 Dec 2026:
  throttled at MemoryHigh, never killed, runs stuck, pages on "Thinking...").
  It replaces itself above `RUNNER_RECYCLE_MB` of private memory (normal
  drain, then `os.execv`, same PID); it pings the systemd watchdog from its
  event loop (never from a thread: a thread keeps pinging while the loop is
  frozen), also during the drain; and while no runner is alive `tail_run`
  ends a watched run nobody will finish via `RunStore.fail_stranded`, which
  never re-queues.
- **A scanned upload's pages not read in time are read afterwards, by the
  runner** (`core/file_ocr_jobs.py`, `FILE_OCR_JOBS`, 14 Dec 2026). The
  answer is built from the pages read and opens with the pages-not-read note
  (`core/page_status.py`: still being read / not read in time / could not be
  read). The job and every page's result live in `file_ocr_jobs` /
  `file_ocr_pages` next to `runs`; its writes are fenced by its lease token
  like a run's. It reads in slices and saves each, so a stop, recycle or
  crash never reads a page twice (unsaved pages are in the per-page OCR
  cache). When done it stores the full text in a NEW collection, then
  updates `thread_files`; the old collection is deleted only when no run is
  active on the thread. A page marked still-being-read must always have a
  job behind it: queue first (`_queue_late_pages`), mark second, and keep
  the not-read-in-time marker if queuing fails. The file GC keeps the
  uploads of threads with an open job.
- **A follow-up reads the thread's documents from their records, not from
  ChromaDB.** `agents/memory._restore_file_context` restores
  `thread_files.extracted_text`; the collection is only the search index for
  a bundle too long to send whole. Nothing may delete `chroma_store/` while
  the app runs: until 14 Dec 2026 every new web worker wiped it (gunicorn
  replaces one every `GUNICORN_MAX_REQUESTS` requests) under the runner's
  open database, and follow-ups were then drafted with no document text and
  no warning. `core/file_gc.py` removes old entries by age. A document whose
  text cannot be loaded is named in the pages-not-read note.
- Run endpoints are owner-only when `USER_AUTH_MODE` is `optional` or
  `required` (`core/user_auth.py`; 404, not 403). `core/identity.py` is a
  different thing: it keeps the model provider out of answers.

Tests: `tests/test_run_store.py`, `test_run_worker.py`,
`test_run_endpoints.py` (real uvicorn + runner over TCP), `test_run_outbox.py`,
`test_run_bus.py`, `test_chat_store_run_id.py`, `test_user_auth.py`,
`test_run_stranded_tail.py`, `test_file_ocr_jobs.py`, `test_page_status.py`,
`test_followup_document_text.py`. Set
`TEST_POSTGRES_URL` to a scratch database to run the Postgres variants.

## Lawyer recommendation (do not regress)

`LAWYER_DIRECTORY=db`: `core/lawyer_store.py` (tables `lr_*`), `lawyer_routes.py`,
`lawyer_codes.py`, `lawyer_identity.py`, `lawyer_directory.py`, texts in
`config/lawyer_listing.py`. Settings: DEPLOYMENT.md "Lawyer recommendation".

- **The user is whoever the checked token says.** Never take a `user_id` or
  `user_role` from the request body here. No valid token: the question is not asked.
- **Only `approved` lawyers are searched.** A change to a name, phone, email or Bar
  Council detail, a new photo or a new past case takes the lawyer off the list until the team approves again.
- **No rating, ranking, fee, paid place or "about me" text** (Bar Council Rule 36;
  Madras HC, P.N. Vignesh v. Bar Council of India, 3 July 2024). Order is nearest
  first, then rotating daily; never by years of experience.
- **Past cases (`top_cases`) reach users only with `LAWYER_SHOW_CASES=1`.** The form has
  no field for the result: claiming wins is advertising.
- **The search shows the lawyer's phone, email and photo** to signed-in users only, at
  most 30 searches an hour each. Nothing about the user goes to a lawyer. What is shown
  must be named in `LISTING_CONSENT`; a change there needs a new version.
- **The photo is redrawn, never kept as uploaded** (`core/lawyer_photo.py`), and is not
  the ID card: the card is for our team only.
- **Names, emails, phones, enrolment numbers, pin codes and codes are never logged.**
  Codes are stored only as keyed hashes.

Tests: `tests/test_lawyer_reco.py` (needs `TEST_POSTGRES_URL`),
`test_lawyer_codes_and_chat.py`, `test_lawyer_directory.py`.

## Code Style

- Python 3.12+
- Use type hints for function signatures
- Use `core.logger.get_logger("ModuleName")` for structured logging (never print())
- Use Pydantic models for request/response schemas
- Use `langchain` abstractions for LLM chains and prompts
- State accessed as dict: `state["key"]` or `state.get("key")` (TypedDict)
- LangChain imports: `langchain.messages` for message types, `langchain_core.messages` for BaseMessage

## LangGraph state discipline (do not regress)

Two silent-failure bugs shipped for months before the 2026-09-09 audit
caught them. Both were latent under `MemorySaver` and only manifested at
parallel fan-out; neither raised an exception. Enforced by
`core/graph_guards.py` + `tests/test_graph_state_isolation.py`.

- **Never mutate `state` in-place** inside a node (`state["x"] = y`).
  Return a dict; LangGraph merges declared keys via reducers. In-place
  writes may not survive checkpoint serialization AND race parallel
  siblings under a shared-state fan-out.
- **Every returned key** must be declared in
  `core/state.py:LegalAgentState`. Undeclared keys have no reducer and
  are silently dropped. Use `NotRequired[T]` for optional fields.
- **Every `Send(node, state)`** must snapshot: `Send(node, dict(state))`.
  Deep-copy is forbidden — the messages list is large and every fan-out
  would allocate a duplicate. Shallow is sufficient because no node
  mutates message objects or shared containers in place (audit
  2026-09-09; guarded by `test_route_after_orchestrator_snapshots_per_send`).
- **Turn on `LAWTECH_STATE_MUTATION_TRAP=1` locally** to catch
  violations at development time — `guarded_node` wraps state in
  `types.MappingProxyType` so any bare assignment raises `TypeError`
  at the offending line. Off by default; MUST NOT be set in prod.
- **In prod**, `guarded_node` still WARNs on regressions — grep
  `agent.log` for `undeclared_state_key` or `in_node_state_mutation`.
  The schema itself is logged once at graph build time as
  `graph_state_schema` (greppable for accidental removals).

## Important Notes

- Local embedding models stored in `./models/` directory (not committed to git)
- The app references Indian legal codes (IPC/BNS, CrPC/BNSS, IEA/BSA) — both old and new provisions
- ES indices: legislation, judgements, drafting, newacts_v1, supreme_court_judgement, constitution, legal_maxims
- Never commit `.env` files or API keys
