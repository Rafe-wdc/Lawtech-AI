"""Shared chat pipeline used by both `/pyapi/search/stream` and `/pyapi/chat`.

This module centralizes the SSE event generation, LangGraph streaming,
integration URL extraction, cache handling, and post-stream persistence —
so both endpoints share the same behavior and new features only need to be
added in one place.

The caller is responsible for parsing its own input format (JSON vs multipart)
and building a `ChatRunnerInputs` dataclass. The pipeline yields SSE-formatted
strings (`"data: {...}\n\n"`).
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import re
import time
from dataclasses import dataclass
from typing import AsyncIterator

from core.chat_store import chat_store
from core.logger import get_logger
from core.response_cache import response_cache, CacheEntry

# NOTE: StreamingHtmlFilter is defined below in this module (not imported
# from a sibling). Kept alongside the transforms so the token filter and
# the terminal `response` filter are edited together — see the module-
# level comment on _normalize_html_layout.

log = get_logger("ChatRunner")


# ---------------------------------------------------------------------------
# Inputs & helpers
# ---------------------------------------------------------------------------

@dataclass
class ChatRunnerInputs:
    """All the per-request inputs the shared pipeline needs.

    Both `/pyapi/chat` and `/pyapi/search/stream` build one of these after
    parsing their own input format.
    """
    agent_graph: object                         # compiled LangGraph
    query: str                                  # user's message text
    thread_id: str                              # thread uuid
    is_first_turn: bool                         # for cache gating
    endpoint_name: str                          # for logging, e.g. "/pyapi/chat"
    preferred_language: str | None = None       # ISO 639-1 override
    file_context: dict | None = None            # pre-built by /chat caller
    integration_token: str | None = None        # FSD JWT for Google/Notion
    cite_appendix: bool | None = None           # Drafting: include REFERENCES & CITATIONS block
    regenerate_of: str | None = None            # Sagar bug #5: refine previous response
    user_id: str | None = None                  # app user id from the payload -> threads.user_id
    user_role: str | None = None                # "lawyer" | "non_lawyer" | "no_login" (core/lawyer_identity.py)
    run_id: str | None = None                   # background run: makes the turn save idempotent
    enable_cache: bool = True                   # /chat disables for uploads
    enable_quality_scoring: bool = True         # 10% sampling
    skip_thread_id_event: bool = False          # caller already emitted it


async def _draft_artifact_event(i: "ChatRunnerInputs", draft_md: str, language: str) -> dict | None:
    """`artifact_done` for a finished draft, stored as the thread's next draft
    version (core.artifact_followup.record_draft). Never fails a request."""
    try:
        from core.artifact_followup import record_draft
        return await record_draft(i.thread_id, draft_md, language)
    except Exception as e:
        log.warning("Draft artifact skipped", endpoint=i.endpoint_name, error=str(e)[:200])
        return None


async def _partial_draft_edit(i: "ChatRunnerInputs") -> dict | None:
    """A follow-up that changes part of the thread's draft, handled without
    the agent graph (core.artifact_followup.try_partial_edit). None when the
    message is anything else, and on any failure — the normal pipeline runs."""
    if i.is_first_turn or i.file_context or i.regenerate_of or i.integration_token:
        return None
    try:
        from core.artifact_followup import try_partial_edit
        return await try_partial_edit(i.thread_id, i.query)
    except Exception as e:
        log.warning("Partial draft edit skipped", endpoint=i.endpoint_name, error=str(e)[:200])
        return None


def _fire_and_forget(coro) -> asyncio.Task:
    """Schedule a coroutine without awaiting it."""
    task = asyncio.create_task(coro)
    task.add_done_callback(lambda t: t.exception())
    return task


def _queue_case_sheet_update(i: "ChatRunnerInputs", turn: int, response: str) -> None:
    """Fold this turn's facts into the thread's case sheet (core/case_sheet.py).

    Fire-and-forget - the answer is already delivered and the next turn reads
    whatever has been saved by then. The user's OWN words go in (i.query), not
    the rewritten query that save_turn stores. Called at every place this
    pipeline saves a turn: a turn saved without it (the partial-edit path did,
    eval 2026-12-08) is only caught up at the next turn's update, so a
    correction made in a draft edit ("Correction: received on 2 July, not
    30 June") was missing from the sheet one turn later.
    """
    if not (turn and response):
        return
    from core.case_sheet import file_text_for_sheet, sheet_updates_enabled, update_case_sheet
    if sheet_updates_enabled():
        _fire_and_forget(update_case_sheet(
            i.thread_id, turn, i.query, response,
            file_text=file_text_for_sheet(i.file_context),
        ))


def _sse(event: dict) -> str:
    return f"data: {json.dumps(event)}\n\n"


def _role_question(i: "ChatRunnerInputs") -> dict | None:
    """The `role_question` event for this turn, if the user should be asked
    whether they are a lawyer (see core.user_role). Never fails a request."""
    try:
        from core.user_role import role_question_event
        event = role_question_event(i.query, i.user_role)
        if event:
            from core.lawyer_directory import is_db
            if is_db():                      # lawyers can ask to be listed only where we keep a list
                from config.lawyer_listing import LISTING_CARD
                event["data"]["if_lawyer"] = LISTING_CARD
            log.info("Role question emitted", endpoint=i.endpoint_name,
                     guess=event["data"]["guess"],
                     confidence=event["data"]["confidence"])
        return event
    except Exception as e:
        log.warning("Role question skipped", endpoint=i.endpoint_name, error=str(e))
        return None


class _AfterAnswerQuestions:
    """What the app may ask the user after the answer: whether they are a
    lawyer, and, for a non-lawyer with a case, whether to recommend one (see
    core.lawyer_offer). Created before the follow-up suggestions are worked
    out, so the case is read meanwhile; `events` is awaited after them."""

    def __init__(self, i: "ChatRunnerInputs", answer: str, offer: bool = True):
        self._role_question = _role_question(i)
        self._card: asyncio.Task | None = None
        if offer:
            from core.lawyer_offer import lawyer_offer
            self._card = asyncio.create_task(lawyer_offer(
                query=i.query, answer=answer, user_role=i.user_role,
                role_asked=self._role_question is not None,
                thread_id=i.thread_id, is_first_turn=i.is_first_turn,
            ))

    async def events(self) -> list[dict]:
        from core.lawyer_offer import attach_offer, wait_for_card
        card = await wait_for_card(self._card) if self._card else None
        return attach_offer(self._role_question, card)


# Defense-in-depth HTML stripper. The drafting validator already strips
# HTML from drafting outputs, but ANY agent (Legislation, Judgment, Scenario,
# Constitution/Maxim, etc.) could in principle emit HTML the frontend
# renders as literal text. This is the last line of defense between the
# LLM and the user.
#
# `<br>` inside a table cell -> space; outside a table -> paragraph break
# (a blank line, since single newlines collapse in markdown). Inside a
# table `\n` terminates the row and the renderer stops reading cells; the
# table prompt explicitly allows `<br>` between bullets inside a cell.
# Outside a table `<br>` is a real visual break the reader expects.
#
# `<hr>` -> `\n---\n`: horizontal rules aren't inside tables in practice,
# so the standard markdown equivalent is safe.
#
# Both `_strip_html_from_response` (terminal) and the token-stream filter
# `StreamingHtmlFilter` (per-token) MUST apply IDENTICAL transforms — if
# they diverge, the client stitching tokens sees a different string than
# the final `response` event and the layout jumps. Invariant enforced by
# the `stream_final_reconciled identical=<bool>` log line in
# ``run_chat_pipeline``. See CLAUDE.md "Streaming = final invariant".
_FINAL_BR_RE = re.compile(r"<br\s*/?>", flags=re.IGNORECASE)
_FINAL_HR_RE = re.compile(r"<hr\s*/?>", flags=re.IGNORECASE)
# Known HTML tags only, so "<Name of Court>" placeholders survive (audit 2026-09-11).
_FINAL_TAG_RE = re.compile(
    r"</?(?:br|hr|p|div|span|b|i|u|s|strong|em|center|font|code|pre|table|thead|tbody|"
    r"tr|td|th|ul|ol|li|h[1-6]|a|img|sup|sub|small|big|blockquote|strike|del|ins|mark|"
    r"html|body|head|style|script|section|article|header|footer)\b(?:\s[^>]*)?/?>",
    flags=re.IGNORECASE,
)


def _br_to_layout(text: str, br_re) -> str:
    """Turn <br> into layout the markdown renderer keeps.

    Outside a table a <br> becomes a paragraph break, the only line break
    that survives rendering. Inside a table row it becomes a space: a
    newline there splits the row and the whole table falls apart.
    """
    out = []
    for line in text.split("\n"):
        if "<br" in line.lower():
            is_row = line.lstrip().startswith("|") or line.count("|") >= 2
            line = br_re.sub(" " if is_row else "\n\n", line)
        out.append(line)
    return "\n".join(out)


def _normalize_html_layout(text: str) -> str:
    """Single source of truth for HTML → markdown layout normalization.

    Both the terminal ``_strip_html_from_response`` and the streaming
    ``StreamingHtmlFilter`` call this so tokens stitched by a client
    render to the same text as the final ``response`` event.
    Idempotent: safe to apply to already-clean text.
    """
    if not text or "<" not in text:
        return text
    out = _br_to_layout(text, _FINAL_BR_RE)
    out = _FINAL_HR_RE.sub("\n---\n", out)
    out, _ = _FINAL_TAG_RE.subn("", out)
    return out


def _strip_html_from_response(text: str) -> str:
    """Strip HTML tags from a final response. See module-level comment."""
    if not text or "<" not in text:
        return text
    out = _normalize_html_layout(text)
    if out != text:
        # Count only real tag removals for the log preview — BR/HR were
        # translated to layout, not stripped.
        _, tag_count = _FINAL_TAG_RE.subn("", out)
        log.warning("Final-response HTML strip",
                    original_len=len(text), normalized_len=len(out),
                    preview=text[:200])
        del tag_count
    return out


class StreamingHtmlFilter:
    """Rolling-buffer HTML normalizer for SSE token streams.

    Applies the SAME transforms as ``_strip_html_from_response`` — <br> to
    paragraph break (or space inside a table row), <hr> to markdown rule,
    remaining tags stripped — but buffers across token boundaries so a
    tag split across chunks ("<b" + "r>") is never emitted mid-flight.
    Model: mirrors ``core.url_filter.StreamingUrlFilter``.

    Contract: ``"".join(push(t) for t in tokens) + flush()`` equals
    ``_strip_html_from_response("".join(tokens))`` — byte-for-byte.
    Enforced by tests in ``tests/test_stream_final_consistency.py``.
    """

    _MAX_BUFFER = 4096

    def __init__(self) -> None:
        self._buffer = ""

    def push(self, token: str) -> str:
        """Feed one streamed token in; return the safe-to-emit prefix out."""
        if not token:
            return ""
        self._buffer += token
        return self._drain()

    def flush(self) -> str:
        """Drain the held buffer on stream close."""
        if not self._buffer:
            return ""
        tail = self._buffer
        self._buffer = ""
        return _normalize_html_layout(tail)

    def _drain(self) -> str:
        """Emit only fully-committed lines from the buffer.

        The `<br>` decision (space in a table row, `\n\n` in prose) needs
        the whole line's pipe count — that context is only available
        once the closing `\n` arrives. Fast-path emitting characters as
        they stream would lose the leading `| Steps |` when a mid-line
        `<br>` later arrives, so we can only emit at newline boundaries.
        A safety valve flushes an unterminated line once it grows past
        `_MAX_BUFFER` so a pathological stream cannot pin unbounded
        memory. Empty and no-`<` fast paths are only safe when we can
        emit the whole buffer at once — anything short of that risks
        the described context loss.
        """
        buf = self._buffer
        if not buf:
            return ""

        last_nl = buf.rfind("\n")
        if last_nl == -1:
            # No committed line yet. If the buffer is small and MIGHT
            # gain a `<`, hold. Also hold when a `<` is already present.
            # Safety valve on unbounded growth.
            if len(buf) >= self._MAX_BUFFER:
                self._buffer = ""
                return _normalize_html_layout(buf)
            return ""

        # At least one committed newline. Emit up to `last_nl + 1`; hold
        # whatever partial line follows so its `<br>` decision has the
        # correct pipe context when the next newline arrives.
        complete = buf[:last_nl + 1]
        pending = buf[last_nl + 1:]
        # Safety valve on the held pending region.
        if len(pending) >= self._MAX_BUFFER:
            self._buffer = ""
            return _normalize_html_layout(buf)
        self._buffer = pending
        return _normalize_html_layout(complete)


# ---------------------------------------------------------------------------
# Integration URL handling (extracted from gateway.py)
# ---------------------------------------------------------------------------

async def _handle_integrations(
    query: str, integration_token: str,
) -> AsyncIterator[tuple[str, dict | None]]:
    """Detect integration URLs, check status, extract content.

    Yields (sse_event_string, integration_context_dict_or_None).
    The final yielded item's dict is the integration_context to inject into state;
    intermediate items yield (event, None).
    """
    from core.integration_service import (
        detect_urls, IntegrationClient, process_integration_urls,
    )
    detected = detect_urls(query)
    if not detected:
        yield ("", None)
        return

    client = IntegrationClient()
    providers_needed = list({d.provider for d in detected})

    for provider in providers_needed:
        provider_urls = [d.url for d in detected if d.provider == provider]
        yield (_sse({
            "type": "integration_status",
            "provider": provider,
            "urls": provider_urls,
            "message": f"{provider.title()} link detected. Checking connection...",
        }), None)

    # Bound the integration status + content extraction call. A stalled
    # FSD JWT check would otherwise hang the entire SSE stream until the
    # outer 300s envelope fires (with no informative event in between).
    # On timeout we emit an integration_error and continue without
    # integration context — the graph proceeds normally.
    from core.settings import INTEGRATION_POLL_TIMEOUT_SEC
    try:
        _, statuses, contents = await asyncio.wait_for(
            process_integration_urls(query, integration_token, client),
            timeout=INTEGRATION_POLL_TIMEOUT_SEC,
        )
    except asyncio.TimeoutError:
        log.warning(
            "Integration status/content fetch timed out",
            timeout_s=INTEGRATION_POLL_TIMEOUT_SEC,
            providers=providers_needed,
        )
        for provider in providers_needed:
            yield (_sse({
                "type": "integration_error",
                "provider": provider,
                "message": (
                    f"{provider.title()} connection is unreachable right "
                    "now — continuing without linked content."
                ),
            }), None)
        yield ("", None)
        return

    # For each disconnected provider, emit an auth_url event
    for provider in providers_needed:
        if not statuses.get(provider, False):
            try:
                auth_url = await asyncio.wait_for(
                    client.get_auth_url(provider, integration_token),
                    timeout=10,
                )
            except asyncio.TimeoutError:
                auth_url = None
            if auth_url:
                yield (_sse({
                    "type": "integration_auth",
                    "provider": provider,
                    "auth_url": auth_url,
                    "message": f"Please connect your {provider.title()} account to access this content.",
                }), None)
            else:
                yield (_sse({
                    "type": "integration_error",
                    "provider": provider,
                    "message": f"Failed to get {provider.title()} authorization URL.",
                }), None)

    # Build combined integration_context if we extracted anything
    if contents:
        combined_text = "\n\n".join(
            f"--- {c.title} ({c.provider}) ---\n{c.content}" for c in contents
        )
        title = contents[0].title if len(contents) == 1 else f"{len(contents)} documents"
        url = contents[0].url if len(contents) == 1 else ", ".join(c.url for c in contents)
        integration_context = {
            "provider": contents[0].provider,
            "title": title,
            "content": combined_text,
            "url": url,
            "metadata": contents[0].metadata if len(contents) == 1 else {},
            "documents": [
                {"provider": c.provider, "title": c.title, "url": c.url,
                 "word_count": len(c.content.split())}
                for c in contents
            ],
        }
        yield (_sse({
            "type": "integration_content",
            "provider": contents[0].provider,
            "title": title,
            "word_count": len(combined_text.split()),
            "message": f"Extracted content from {title}.",
        }), integration_context)
    else:
        yield ("", None)


# ---------------------------------------------------------------------------
# Main pipeline
# ---------------------------------------------------------------------------

async def run_chat_pipeline(
    inputs: ChatRunnerInputs,
    build_initial_state,       # callable from gateway to build the state dict
    followup_suggestions_fn,   # async callable (query, response, agents) -> list[str]
    async_timeout_cm,          # context manager factory (async_timeout)
    node_status_map: dict[str, str],
) -> AsyncIterator[str]:
    """Run the full chat pipeline and yield SSE-formatted strings.

    Callbacks are passed in instead of imported to avoid circular imports
    with gateway.py.
    """
    i = inputs
    if not i.skip_thread_id_event:
        yield _sse({"type": "thread_id", "data": i.thread_id})
    start = time.perf_counter()

    # --- Cache check (first turn only) -------------------------------------
    if i.enable_cache and i.is_first_turn:
        cached = response_cache.get(
            i.query,
            language=(i.preferred_language or ""),
            cite_appendix=i.cite_appendix,
        )
        if cached:
            _hit_start = time.perf_counter()
            yield _sse({"type": "status", "message": "Returning cached response..."})
            yield _sse({"type": "response", "content": cached.response})

            # Emit the same `sources` event the non-cached path emits so
            # frontend consumers see sources consistently. Sanitise to drop
            # external web URLs (Scenario grounding, tier-3 web_search_fallback)
            # while keeping HC S3 and SCI api.sci.gov.in links.
            from core.url_filter import sanitize_source_records as _sanitize_srcs
            _clean_cached_sources = _sanitize_srcs(cached.source_metadata)
            if _clean_cached_sources:
                yield _sse({"type": "sources", "data": _clean_cached_sources})

            questions = _AfterAnswerQuestions(i, cached.response)

            # Generate follow-up suggestions on demand (cheap vs the full
            # agent pipeline we just avoided). Cached entries don't store
            # suggestions to keep CacheEntry simple.
            try:
                suggestions = await followup_suggestions_fn(
                    i.query, cached.response, cached.agents_used,
                )
                if suggestions:
                    yield _sse({"type": "followup_suggestions", "data": suggestions})
            except Exception as e:
                log.warning("Cached followup suggestions failed",
                            endpoint=i.endpoint_name, error=str(e))

            for question in await questions.events():
                yield _sse(question)

            # Persist this turn to chat history even on a cache hit — otherwise
            # Turn 2 loads empty context from Postgres and the assistant
            # silently "forgets" Turn 1. Typed state (user_intent, task,
            # tasks_planned) is empty because the orchestrator did not run;
            # tasks_planned_json carries agents_used from the cached entry so
            # the follow-up router still sees what produced the answer.
            cached_turn = 0
            try:
                cached_turn = await chat_store.save_turn(
                    i.thread_id, i.query, cached.response,
                    user_intent_json="",
                    task="",
                    tasks_planned_json=json.dumps(cached.agents_used or []),
                    primary_artifact_kind="",
                    user_id=i.user_id or "",
                    run_id=i.run_id or "",
                )
            except Exception as e:
                log.error("Failed to save cached turn to chat history",
                          endpoint=i.endpoint_name, error=str(e))
            _queue_case_sheet_update(i, cached_turn, cached.response)

            # Observability: record request in the same log as live paths,
            # tagged with fallback_used=False so operators can distinguish
            # cache-served turns from graph-served ones via total_latency_ms.
            _hit_latency_ms = int((time.perf_counter() - _hit_start) * 1000)
            _fire_and_forget(chat_store.log_request(
                thread_id=i.thread_id,
                endpoint=i.endpoint_name,
                query_preview=i.query[:300],
                user_language=(i.preferred_language or "en"),
                tasks_planned=[],
                agents_used=cached.agents_used or [],
                total_latency_ms=_hit_latency_ms,
                total_tokens=cached.tokens_consumed or 0,
                fallback_used=False,
                is_blocked=False,
            ))

            # On cache hit, replay the originally-captured per-LLM-call
            # token breakdown if it was stored. Older cache entries (pre
            # token_usage support) only stored the aggregate int — synthesise
            # a minimal token_usage from that for shape consistency.
            # `repair_zero_total` covers the third case: the stored dict is
            # populated but all-zero because the live ContextVar tracker was
            # lost on the request that filled the cache. Falling back to the
            # per-agent AgentResult sum (`cached.tokens_consumed`) keeps the
            # emitted total honest instead of silently zero.
            from core.token_tracker import repair_zero_total
            cached_token_usage = repair_zero_total(
                cached.token_usage or {
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "total_tokens": cached.tokens_consumed or 0,
                    "cache_read_tokens": 0,
                    "cache_creation_tokens": 0,
                    "reasoning_tokens": 0,
                    "cost_usd": 0.0,
                    "by_agent": {},
                    "calls": [],
                },
                cached.tokens_consumed or 0,
            )
            # Align the cached `done` event with the non-cached emission
            # (see the terminal `done` yield below). Frontend consumers
            # rely on `conversation_turn`, `query_rewritten`,
            # `effective_query` being present on EVERY done event;
            # omitting them on cache hits broke consumers that treat the
            # payload as invariant. Cache hits use turn from save_turn,
            # query not rewritten (no memory step ran), effective_query=None.
            yield _sse({
                "type": "done",
                "agents_used": cached.agents_used,
                "token_usage": cached_token_usage,
                "thread_id": i.thread_id,
                "conversation_turn": cached_turn,
                "query_rewritten": False,
                "effective_query": None,
                "source_metadata": _clean_cached_sources,  # kept for backward compat
                "cached": True,
            })
            log.info("Cache hit", endpoint=i.endpoint_name,
                     agents=cached.agents_used, turn=cached_turn)
            return

    # --- Partial edit of the thread's draft ---------------------------------
    # "Make ground B stronger" changes one section; rewriting the whole draft
    # for it is slow and risks changing what the advocate did not ask about.
    # Only when DRAFT_ARTIFACT_EVENTS=1 and the thread already has a draft;
    # a question, a whole-draft request or any failure returns None here and
    # the pipeline below runs exactly as before.
    from core.artifact_followup import enabled as _artifact_enabled
    if _artifact_enabled() and not i.is_first_turn:
        yield _sse({"type": "status", "agent": "drafting", "message": "Checking your draft..."})
        # Start the request's token tracker now so the routing and edit calls
        # are counted; the pipeline below reuses it if the edit does not apply.
        from core.token_tracker import get_tracker as _edit_tracker, start_request as _edit_start
        _tk = _edit_tracker() or _edit_start()
        _edit = await _partial_draft_edit(i)
        if _edit is not None:
            yield _sse(_edit["patch"])
            yield _sse({"type": "response", "content": _edit["markdown"]})
            _edit_turn = 0
            try:
                _edit_turn = await chat_store.save_turn(
                    i.thread_id, i.query, _edit["markdown"],
                    task="Drafting", tasks_planned_json=json.dumps(["Drafting"]),
                    primary_artifact_kind="draft",
                    user_id=i.user_id or "",
                    run_id=i.run_id or "",
                )
            except Exception as e:
                log.error("Failed to save chat history (partial edit)",
                          endpoint=i.endpoint_name, error=str(e))
            _queue_case_sheet_update(i, _edit_turn, _edit["markdown"])
            _edit_ms = (time.perf_counter() - start) * 1000
            _edit_usage = _tk.to_dict(include_calls=True) if _tk else {}
            _fire_and_forget(chat_store.log_request(
                thread_id=i.thread_id, endpoint=i.endpoint_name,
                query_preview=i.query[:200],
                user_language=(i.preferred_language or "en"),
                tasks_planned=["Drafting"], agents_used=["Drafting"],
                total_latency_ms=int(_edit_ms),
                total_tokens=int(_edit_usage.get("total_tokens") or 0),
                fallback_used=False, is_blocked=False,
            ))
            yield _sse({
                "type": "done",
                "agents_used": ["Drafting"],
                "token_usage": _edit_usage,
                "thread_id": i.thread_id,
                "conversation_turn": _edit_turn,
                "query_rewritten": False,
                "effective_query": None,
                "partial_edit": True,
            })
            log.info("Partial draft edit served", endpoint=i.endpoint_name,
                     sections=_edit["sections"], latency_ms=round(_edit_ms))
            return

    # --- Integration URL handling ------------------------------------------
    integration_context_dict: dict | None = None
    if i.integration_token:
        async for sse_event, ctx in _handle_integrations(i.query, i.integration_token):
            if sse_event:
                yield sse_event
            if ctx is not None:
                integration_context_dict = ctx

    # --- Build state + run graph -------------------------------------------
    initial_state = build_initial_state(
        i.query, i.thread_id,
        file_context=i.file_context,
        preferred_language=i.preferred_language,
        cite_appendix=i.cite_appendix,
        regenerate_of=i.regenerate_of,
    )
    if integration_context_dict:
        initial_state["integration_context"] = integration_context_dict

    config = {"configurable": {"thread_id": i.thread_id}}

    # Langfuse tracing (optional, fail-safe). When configured, attach the
    # callback so the whole graph run — every agent node + underlying LLM
    # call — is captured as one trace, grouped by thread_id in the Langfuse
    # UI. get_langfuse_callback() returns None when tracing is unavailable,
    # so this is a no-op that never affects the request path.
    from core.tracing import get_langfuse_callback, trace_metadata
    _lf_handler = get_langfuse_callback()
    if _lf_handler is not None:
        config["callbacks"] = [_lf_handler]
        config["metadata"] = trace_metadata(
            thread_id=i.thread_id, endpoint=i.endpoint_name,
        )

    # Initialise the per-request token tracker. Every LLM call made by
    # any agent / orchestrator step on this asyncio task (and its
    # spawned children, since asyncio propagates contextvars) will
    # accumulate into this instance. Read out at the end and surface
    # in the `done` SSE event.
    # /pyapi/chat starts the tracker before process_files runs so Vision
    # OCR tokens land in the same tracker; reuse it when present instead
    # of overwriting (which would drop the FileProcessor calls already
    # recorded during file processing).
    from core.token_tracker import (
        get_tracker as _get_token_tracker,
        start_request as _start_token_tracking,
    )
    token_tracker = _get_token_tracker() or _start_token_tracking()

    step_count = 0
    final_response = ""
    agents_used: list[str] = []
    tasks_planned_stream: list[str] = []
    user_language_stream = "en"
    total_tokens = 0
    all_source_metadata: list[dict] = []
    effective_query = i.query
    query_rewritten = False
    followup_kind_stream = ""

    # Bug 3 fix (2026-09-09): the token stream and the terminal `response`
    # event MUST render to the same text. `StreamingHtmlFilter` applies the
    # SAME transforms as `_strip_html_from_response` and buffers across
    # token boundaries so a tag split as "<b" + "r>" never leaks through.
    # `stitched_tokens_buf` accumulates every emitted token for a byte-for-
    # byte reconciliation check against `final_response` at end-of-stream.
    # See CLAUDE.md "Streaming = final invariant".
    html_filter = StreamingHtmlFilter()
    stitched_tokens_buf: list[str] = []
    reset_emitted = False

    # Reset the per-request audit-status contextvar. self_refine sets this
    # to "unverified" when the critic can't run so the response envelope
    # can carry an x_audit_status field. See core/audit_status.py.
    from core.audit_status import reset_audit_status, get_audit_status
    reset_audit_status()
    # Track whether any agent fell back to web-grounded search (Tier 3).
    # If true, the response reflects a non-deterministic branch (ES-hits
    # vs web-fallback flips on repeat calls when the relevance gate is
    # borderline), so we must NOT cache it — the next user with the same
    # query would get the wrong branch pinned for the TTL. See the
    # RESPONSE_CACHE_ENABLED comment in core/settings.py.
    any_fallback_used = False
    any_agent_errored = False  # audit 2026-09-15: degraded answers are not cached
    # Track whether the guardrail rewrote final_response into a block
    # message. Caching a block would replay it to every subsequent user
    # of the same query text for the TTL.
    turn_is_blocked = False

    # Per-turn typed state captured for Level 1 of the follow-up simplification
    # (see docs/followup_pipeline_simplification_plan.md). Persisted alongside
    # user_query/ai_response so Turn N+1 can inherit the previous turn's
    # decisions instead of re-deriving them from chat-history text.
    turn_user_intent = None            # UserIntent | None from orchestrator plan
    turn_task = ""                     # primary task from orchestrator plan
    turn_primary_artifact_kind = ""    # "draft" when Drafting produced content

    try:
        # Seed the request-scoped deadline (CHAT_REQUEST_DEADLINE_S = the
        # outer envelope minus 15s slack for final `response`/`sources`/
        # `done` events; 465s of 480s since 2026-10-16).
        # Deeply nested `bounded_wait_for` calls clamp their local
        # timeouts to what's left, so a slow judge doesn't blow the
        # budget for the refiner. Contextvar propagates to every child
        # asyncio task spawned during the graph run; when this SSE
        # generator ends the contextvar's scope ends with it.
        from core.deadline import set_deadline_seconds
        from core.settings import CHAT_REQUEST_DEADLINE_S, CHAT_REQUEST_TIMEOUT_S
        set_deadline_seconds(CHAT_REQUEST_DEADLINE_S)
        async with async_timeout_cm(CHAT_REQUEST_TIMEOUT_S):
            async for event in i.agent_graph.astream(
                initial_state,
                config=config,
                stream_mode=["updates", "custom"],
            ):
                mode, chunk = event

                # --- Custom events: token-by-token streaming ---
                if mode == "custom":
                    if isinstance(chunk, dict):
                        kind = chunk.get("type")
                        if kind == "token":
                            safe = html_filter.push(chunk["content"])
                            if safe:
                                stitched_tokens_buf.append(safe)
                                yield _sse({"type": "token", "content": safe})
                        elif kind == "token_reset":
                            # An upstream retry / rewrite told the client
                            # to clear its buffer. Drop everything we've
                            # tracked so the reconciliation compares only
                            # the post-reset stream to final_response, and
                            # reset the HTML filter so an in-flight tag
                            # from the pre-reset stream is discarded.
                            html_filter = StreamingHtmlFilter()
                            stitched_tokens_buf.clear()
                            reset_emitted = True
                            yield _sse({"type": "token_reset"})
                        elif kind == "drafting_progress":
                            # Required fields kept first so old consumers reading
                            # {section,total,title} stay happy. Optional fields
                            # added over time:
                            #   - status, char_count, error: Phase C
                            #   - index, start_order: BUG-13 (stable natural
                            #     section index for frontend slot rendering;
                            #     start_order is the parallel-execution order
                            #     for debugging only).
                            dp_event: dict = {
                                "type": "drafting_progress",
                                "section": chunk["section"],
                                "total": chunk["total"],
                                "title": chunk["title"],
                            }
                            for optional in ("status", "char_count", "error",
                                             "index", "start_order"):
                                if optional in chunk:
                                    dp_event[optional] = chunk[optional]
                            yield _sse(dp_event)
                        elif kind == "draft_plan":
                            # Draft side panel: open with the section plan.
                            from core.artifact_followup import preview_start as _pv_start
                            _ev = await _pv_start(i.thread_id, chunk.get("sections") or [])
                            if _ev:
                                yield _sse(_ev)
                        elif kind == "draft_section":
                            # ...and fill each pair in as it is written.
                            from core.artifact_followup import preview_section as _pv_section
                            _ev = _pv_section(i.thread_id, chunk.get("index", 0),
                                              chunk.get("headings") or [], chunk.get("text", ""))
                            if _ev:
                                yield _sse(_ev)
                        elif kind == "draft_incomplete":
                            yield _sse({
                                "type": "draft_incomplete",
                                "failed_sections": chunk["failed_sections"],
                                "total_sections": chunk["total_sections"],
                                "completed_sections": chunk["completed_sections"],
                            })
                        elif kind == "queue_status":
                            yield _sse({
                                "type": "status",
                                "agent": "queue",
                                "message": chunk.get("message", "Waiting for available slot..."),
                            })
                        elif kind == "progress":
                            yield _sse(chunk)
                        elif kind == "heartbeat":
                            # SSE comment: keeps proxies from closing an idle
                            # stream during a long model call; parsers ignore
                            # lines starting with ":".
                            yield ": ping\n\n"
                    continue

                # --- Update events: node-level progress ---
                for node_name, update in chunk.items():
                    step_count += 1
                    status_msg = node_status_map.get(node_name, f"Processing {node_name}...")
                    yield _sse({
                        "type": "status",
                        "agent": node_name,
                        "message": status_msg,
                    })

                    if node_name == "memory" and "query" in update:
                        effective_query = update["query"]
                        query_rewritten = effective_query != i.query
                        history_msgs = update.get("chat_history", [])
                        yield _sse({
                            "type": "context",
                            "query_rewritten": query_rewritten,
                            "effective_query": effective_query if query_rewritten else None,
                            "history_turns": len(history_msgs) // 2,
                            "has_summary": bool(update.get("summary_text")),
                        })

                    if node_name == "memory" and "user_language" in update:
                        user_language_stream = update.get("user_language", "en") or "en"

                    if node_name == "memory" and "followup_kind" in update:
                        followup_kind_stream = update.get("followup_kind") or ""

                    if "final_response" in update and update["final_response"]:
                        final_response = update["final_response"]

                    if "tasks_planned" in update and update["tasks_planned"]:
                        tasks_planned_stream = update["tasks_planned"]
                        agents_used = update["tasks_planned"]
                        yield _sse({"type": "agents_planned", "agents": agents_used})

                    # Capture the primary task + typed intent from the
                    # orchestrator plan node so we can persist them on this
                    # turn (see docs/followup_pipeline_simplification_plan.md).
                    # `task` is the LLM-picked primary; `user_intent` is the
                    # typed extractor output. Both may appear in the same
                    # update or in separate updates depending on the graph
                    # flush schedule; both branches are last-write-wins which
                    # matches the graph's own reducer behaviour.
                    if "task" in update and update["task"]:
                        turn_task = update["task"]
                    if "user_intent" in update and update["user_intent"] is not None:
                        turn_user_intent = update["user_intent"]

                    if "agent_results" in update:
                        for name, r in update["agent_results"].items():
                            if hasattr(r, "tokens_consumed"):
                                total_tokens += r.tokens_consumed or 0
                            # Any agent that fell back to web-grounded
                            # search (Tier 3) taints the response for
                            # caching purposes — see any_fallback_used
                            # init comment above.
                            if getattr(r, "fallback_used", False):
                                any_fallback_used = True
                            if getattr(r, "error", None):
                                any_agent_errored = True
                            # Mark the turn as producing a modifiable draft
                            # artefact whenever Drafting returned content
                            # without an error. Level 2 uses this signal to
                            # route follow-up directives ("in Marathi", "add
                            # a prayer clause") through a fast-path modifier
                            # instead of re-running the full drafting pipeline.
                            if (
                                name == "Drafting"
                                and getattr(r, "content", "")
                                and not getattr(r, "error", None)
                            ):
                                turn_primary_artifact_kind = "draft"

                    if "source_metadata" in update and update["source_metadata"]:
                        all_source_metadata = update["source_metadata"]

                    if "is_blocked" in update and update["is_blocked"]:
                        turn_is_blocked = True

    except TimeoutError:
        log.error("Stream timed out after 300s",
                  endpoint=i.endpoint_name, thread_id=i.thread_id[:12])
        yield _sse({"type": "error", "data": "Request timed out. Please try a simpler query."})
    except Exception as e:
        log.error("Stream error", endpoint=i.endpoint_name, error=str(e))
        # Scrub brand/model tokens before surfacing the upstream exception
        # text. SDK errors often carry "google.genai" / "gemini" /
        # "openai" / "anthropic" identifiers that must not reach the user.
        from core.redact import redact_brands
        yield _sse({"type": "error", "data": redact_brands(str(e))})

    # --- Final events ------------------------------------------------------
    # Drain any buffered in-flight HTML fragment from the streaming filter
    # so the stitched-tokens buffer matches what the client rendered live.
    _stream_tail = html_filter.flush()
    if _stream_tail:
        stitched_tokens_buf.append(_stream_tail)
        yield _sse({"type": "token", "content": _stream_tail})

    # Strip any HTML before delivery. validate_draft already runs in the
    # drafting agent, but this catches HTML from any other agent path too.
    final_response = _strip_html_from_response(final_response)

    # Reconciliation — the "streaming = final" invariant (see CLAUDE.md).
    # When the terminal `response` event diverges from what we streamed
    # (post-stream self_refine rewrite, guardrail sanitization, ...), emit
    # a `token_reset` so clients that display the live stream clear their
    # buffer and re-render from the response payload. Emit ONLY on real
    # divergence — a matching stream is the fast path. `identical` is
    # logged unconditionally so grep on `identical=False` shows the
    # regression rate live.
    stitched_tokens = "".join(stitched_tokens_buf)
    stream_identical = stitched_tokens == final_response
    if final_response and not stream_identical and not reset_emitted:
        yield _sse({"type": "token_reset"})
        reset_emitted = True
    log.info(
        "stream_final_reconciled",
        endpoint=i.endpoint_name,
        thread_id=i.thread_id[:12],
        stitched_len=len(stitched_tokens),
        final_len=len(final_response),
        identical=stream_identical,
        reset_emitted=reset_emitted,
    )

    # Draft side panel: the same draft as layout blocks (see
    # docs/draft_panel_frontend_contract.md). Sent before `response` so a
    # panel-aware client can open the panel first; clients without the panel
    # ignore the event and render `response` as today. Off unless
    # DRAFT_ARTIFACT_EVENTS=1.
    if final_response and turn_primary_artifact_kind == "draft":
        _artifact_ev = await _draft_artifact_event(i, final_response, user_language_stream)
        if _artifact_ev:
            yield _sse(_artifact_ev)

    if final_response:
        yield _sse({"type": "response", "content": final_response})

    # Web-grounded sources (Scenario grounding, tier-3 web_search_fallback)
    # are resolved from Google's redirect links to the real page and kept
    # for the sources panel; records with no URL are dropped. HC S3 and SCI
    # api.sci.gov.in links kept as before. The answer text stays URL-free.
    from core.url_filter import sanitize_source_records as _sanitize_srcs
    from core.web_sources import resolve_web_source_records as _resolve_web
    all_source_metadata = _sanitize_srcs(await _resolve_web(all_source_metadata))

    if all_source_metadata:
        yield _sse({"type": "sources", "data": all_source_metadata})

    if final_response:
        # A blocked message gets no offer.
        questions = _AfterAnswerQuestions(i, final_response, offer=not turn_is_blocked)
        try:
            suggestions = await followup_suggestions_fn(i.query, final_response, agents_used)
            if suggestions:
                yield _sse({"type": "followup_suggestions", "data": suggestions})
        except Exception as e:
            log.warning("Followup suggestions failed",
                        endpoint=i.endpoint_name, error=str(e))

        for question in await questions.events():
            yield _sse(question)

    elapsed_ms = (time.perf_counter() - start) * 1000
    log.info("Stream completed",
             endpoint=i.endpoint_name, steps=step_count,
             duration_ms=f"{elapsed_ms:.0f}")

    # --- Post-stream persistence + logging ---------------------------------
    # Fire-and-forget request log (to SQLite for observability)
    _fire_and_forget(chat_store.log_request(
        thread_id=i.thread_id,
        endpoint=i.endpoint_name,
        query_preview=i.query[:300],
        user_language=user_language_stream,
        tasks_planned=tasks_planned_stream,
        agents_used=agents_used,
        total_latency_ms=int(elapsed_ms),
        total_tokens=total_tokens,
        fallback_used=False,
        is_blocked=False,
    ))

    # Quality scoring — per-agent sample rate handled by should_score()
    # (retrieval agents 10%, Drafting 5%). Fire-and-forget.
    if i.enable_quality_scoring and final_response:
        from core.quality import score_response, should_score
        if should_score(agents_used):
            _fire_and_forget(score_response(
                query=i.query,
                response=final_response,
                agents_used=agents_used,
                thread_id=i.thread_id,
            ))

    # Save chat history + per-turn typed state (Level 1 of the follow-up
    # simplification: docs/followup_pipeline_simplification_plan.md).
    conversation_turn = 0
    if final_response:
        # Serialise UserIntent to JSON if we captured one. UserIntent is a
        # Pydantic BaseModel so model_dump_json() is available; a bare LLM-
        # failure fallback (default_intent) still serialises cleanly.
        _intent_json = ""
        if turn_user_intent is not None:
            try:
                _intent_json = turn_user_intent.model_dump_json()
            except Exception as e:
                # Non-fatal — turn still persists, next turn just won't
                # have the typed intent to inherit.
                log.warning("Failed to serialise user_intent; storing empty",
                            error=str(e)[:200])
        try:
            conversation_turn = await chat_store.save_turn(
                i.thread_id, effective_query, final_response,
                user_intent_json=_intent_json,
                task=turn_task,
                tasks_planned_json=json.dumps(tasks_planned_stream or []),
                primary_artifact_kind=turn_primary_artifact_kind,
                user_id=i.user_id or "",
                run_id=i.run_id or "",
            )
        except Exception as e:
            log.error("Failed to save chat history",
                      endpoint=i.endpoint_name, error=str(e))

    if not turn_is_blocked:
        _queue_case_sheet_update(i, conversation_turn, final_response)

    # Compute token usage NOW so it's available for both the cache write
    # and the done event below. Previously this assignment lived AFTER the
    # cache-set block, which crashed every streaming first-turn request
    # with UnboundLocalError on `token_usage_dict` (see prod error.log
    # circa 2026-06-04, plus the chronic flakiness of
    # tests/integration/test_api.py::test_stream_final_event_has_result).
    from core.token_tracker import repair_zero_total
    token_usage_dict = repair_zero_total(
        token_tracker.to_dict(include_calls=True), total_tokens,
    )

    # Cache first-turn responses. We SKIP caching when:
    #   - uploads / integration context were used (per-request content)
    #   - the guardrail rewrote the response into a block message
    #     (would replay the block to every future user of the same query)
    #   - any agent fell back to web-grounded search (the response reflects
    #     a non-deterministic branch — see any_fallback_used init comment)
    #   - the token tracker AND per-agent sum both came back zero
    #     (would poison every future cache hit with a zero-token replay —
    #     see the "token_usage should never be 0" invariant)
    _emitted_total = (token_usage_dict.get("total_tokens") or 0)
    cacheable = (
        i.enable_cache
        and i.is_first_turn
        and final_response
        and not i.file_context
        and not integration_context_dict
        and not turn_is_blocked
        and not any_fallback_used
        and not any_agent_errored
        and _emitted_total > 0
    )
    if cacheable:
        response_cache.set(
            i.query,
            CacheEntry(
                response=final_response,
                source_metadata=all_source_metadata,
                agents_used=agents_used,
                tokens_consumed=total_tokens,
                token_usage=token_usage_dict,
            ),
            language=(i.preferred_language or ""),
            cite_appendix=i.cite_appendix,
        )

    # Done event — includes the detailed per-agent / per-model / per-call
    # token breakdown captured by the request-scoped tracker.
    # The previously-emitted flat `total_tokens` int has been removed in
    # favour of `token_usage.total_tokens`; clients should read that.
    #
    # `x_audit_status` is present ONLY when the self_refine critic could
    # not run (transport/parse/timeout) and the response ships without
    # a completed audit. Ops and eval scripts filter on this field to
    # identify runs where the verifier was unavailable; end users see
    # no UI change (there is no user-facing banner — see CLAUDE.md
    # "Verifier fail-closed discipline"). Absent field = audit ran.
    _done_event = {
        "type": "done",
        "agents_used": agents_used,
        "token_usage": token_usage_dict,
        "thread_id": i.thread_id,
        "conversation_turn": conversation_turn,
        "query_rewritten": query_rewritten,
        "effective_query": effective_query if query_rewritten else None,
        # The rewriter's label for a follow-up (recall, legal, judgment,
        # draft, draft_edit, document, new_matter, chat); "" on a first turn
        # or when not labelled. Additive - for logs and eval scripts.
        "followup_kind": followup_kind_stream,
    }
    _audit_status = get_audit_status()
    if _audit_status:
        _done_event["x_audit_status"] = _audit_status
    yield _sse(_done_event)