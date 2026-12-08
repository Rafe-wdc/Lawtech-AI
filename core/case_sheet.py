"""Case sheet — the facts of the matter(s) discussed in one conversation thread.

Why this exists (prod test 2026-12-07, 12-turn cheque matter, two runs):
questions that depend on facts given earlier in the chat failed. "What was
the cheque number again?" and "What did I say the loan amount was?" were
answered "not contained in the available record" 4 times out of 4. The facts
were in turn 1, but:

- older turns survive only in the rolling summary, which keeps 300
  characters of each answer and no numbers, and which no answering agent
  reads;
- the agents see at most the last 5 turns, and their rules tell them to
  answer from what they retrieved, so a fact from the chat looked "missing";
- the rewriter saw earlier answers cut at 1,500 characters, so "the first
  judgment you listed" could not be resolved when it sat further down.

The sheet is a small structured record kept on the thread
(`threads.case_sheet_json`) and updated after every saved turn, in the
background, by one Gemini Flash call that returns only what the turn ADDS
or CHANGES. Code, not the model, applies the change, so a fact is never
dropped by a later rewrite of the whole sheet:

- facts come only from the user's own words (or an uploaded file's text),
  never from the assistant's answer, and each value must appear in that text
  (checked in code, not trusted to the model);
- a correction ("actually it was 2 July") replaces the value and keeps the
  old one as history; a different value WITHOUT a correction is kept as a
  conflict so the answering agent asks the user instead of picking one;
- judgments are recorded in the order the answer cites them, with the name
  checked to appear word for word in that answer, so "the first judgment you
  listed" resolves to the exact case;
- facts of different matters (another client, another dispute) are kept
  apart, and a general question not about any matter uses a "general" bucket.

Readers: the rewriter (agents/memory.py), every answering agent through
`conversation_context_block` (except Drafting, which gets the facts through
the rewritten query and the earlier draft), and the Conversation agent that
answers questions about the chat itself.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from typing import Literal

from pydantic import BaseModel, Field

from core.logger import get_logger, short_err

log = get_logger("CaseSheet")

SHEET_VERSION = 1
GENERAL_ID = "G"
MAX_MATTERS = 6
MAX_FACTS_PER_MATTER = 60
MAX_JUDGMENTS_PER_MATTER = 30
MAX_SECTIONS_PER_MATTER = 25
MAX_OUTPUTS_PER_MATTER = 15
USER_CHARS = 8_000
FILE_CHARS = 8_000
ANSWER_CHARS = 12_000
UPDATE_TIMEOUT_S = 60
MAX_CATCH_UP = 3
# Prompt budget for the block given to answering agents. The sheet of a long
# matter is typically 1-3k characters; past this the other matters shrink to
# their labels.
BLOCK_CHARS = 6_000


# ---------------------------------------------------------------------------
# Model output: the change one turn makes (applied by code)
# ---------------------------------------------------------------------------

class FactUpdate(BaseModel):
    matter: str = Field(..., description="Id of the matter the fact belongs to ('M1', 'M2', ...), or 'NEW' for the matter this message starts")
    label: str = Field(..., description="Short name of what the value is, e.g. 'cheque number', 'date notice received by accused', 'loan amount', 'accused', 'child's age'. Reuse the sheet's label when the fact is already there.")
    value: str = Field(..., description="The value copied EXACTLY as written in the source text - same words, digits and format")
    source: Literal["user", "document"] = Field(..., description="'user' when the value is in the user's message, 'document' when it is in the uploaded document text")
    change: Literal["new", "correction", "conflict"] = Field(
        "new", description="'new' for a fact not in the sheet (or the same value again); 'correction' when the user says the earlier value was wrong or has changed; 'conflict' when a different value is given without saying the earlier one was wrong")


class JudgmentRef(BaseModel):
    name: str = Field(..., description="Case name exactly as written in the assistant's answer")
    citation: str = Field("", description="Citation exactly as written in the answer, if any")


class SheetDelta(BaseModel):
    matter: str = Field(..., description="Id of the matter this turn is about ('M1', ...); 'NEW' when the user starts a different case; 'NONE' for a general legal question not about any of the user's cases")
    new_matter_label: str = Field("", description="Only with matter='NEW': a short label (client and nature of the case)")
    facts: list[FactUpdate] = Field(default_factory=list)
    sections: list[str] = Field(default_factory=list, description="Acts and sections this turn applies to the matter, as written")
    judgments: list[JudgmentRef] = Field(default_factory=list, description="Judgments the assistant's answer cites, in the order they first appear")
    output_kind: Literal["answer", "draft", "list", "summary"] = Field("answer", description="What the assistant's answer delivered")
    output_title: str = Field("", description="For a draft or a list: its title as written in the answer")


CASE_SHEET_PROMPT = """You maintain the case sheet of a conversation between an Indian lawyer (the user) and a legal assistant. The sheet records the facts of the user's matter(s) so later answers can use them without the user repeating them. Read the current sheet and the NEW TURN, and return ONLY what this turn adds or changes.

Rules
1. Facts come ONLY from the user's message (source "user") or from the uploaded document text (source "document"). Never take a fact from the assistant's answer, and never record anything the assistant inferred or calculated (deadlines, limitation dates, totals, suggested courts).
2. Copy every value EXACTLY as written in the source: same words, digits, spelling and format. Do not convert dates, amounts or names, do not translate them. If a value is not written in the source, do not record it.
3. A fact is a specific detail of the matter: a person or party and their role, an age, a date and what happened on it, an amount and what it is for, a cheque / FIR / case / survey / vehicle / account number, a bank and branch, a police station, a court, a place, a relationship, a share, an income, a document the user has. Use a short label that says what the value is.
4. When the sheet already has the fact, reuse its label exactly. When the user gives a different value for it: change = "correction" if the user says the earlier value was wrong or has changed ("correction", "actually", "not X", "I meant", "sorry, it was"); otherwise change = "conflict".
5. Matters: a matter is one client's case or dispute. Use the existing matter id when the turn is about it. Use matter = "NEW" with a new_matter_label only when the user starts a DIFFERENT case (another client, another dispute) - never for a new question about the same case. Use matter = "NONE" for a general legal question that is not about any of the user's cases.
6. judgments: every court judgment the ASSISTANT'S ANSWER cites, in the order they first appear, with the case name and the citation copied exactly as written there.
7. sections: the Acts and sections this turn applies to the matter, as written (for example "Section 138 of the Negotiable Instruments Act, 1881").
8. output_kind / output_title: what the answer delivered; for a draft or a list give its title as written in the answer.
9. Return empty lists when the turn adds nothing.

CURRENT CASE SHEET (JSON):
{sheet}

NEW TURN (turn {turn})
User's message:
{user_text}

Uploaded document text (may be empty):
{file_text}

Assistant's answer:
{answer}"""


# ---------------------------------------------------------------------------
# Stored shape (plain dict, JSON in threads.case_sheet_json)
# ---------------------------------------------------------------------------
# {"version": 1, "turn": 7, "active": "M1",
#  "matters": [{"id": "M1", "label": "...", "turn": 1,
#               "facts": [{"label", "value", "source", "turn",
#                          "history": [{"value", "turn", "replaced_turn"}],
#                          "conflict": {"value", "turn"} | absent}],
#               "sections": [{"text", "turn"}],
#               "judgments": [{"name", "citation", "turn", "rank"}],
#               "outputs": [{"turn", "kind", "title"}]}]}

def empty_sheet() -> dict:
    return {"version": SHEET_VERSION, "turn": 0, "active": "", "matters": []}


def parse_sheet(raw: str | dict | None) -> dict:
    """Stored JSON -> sheet dict. Anything unreadable becomes an empty sheet."""
    if isinstance(raw, dict):
        sheet = raw
    elif not raw:
        return empty_sheet()
    else:
        try:
            sheet = json.loads(raw)
        except (ValueError, TypeError):
            log.warning("case_sheet_unreadable", preview=str(raw)[:80])
            return empty_sheet()
    if not isinstance(sheet, dict) or not isinstance(sheet.get("matters"), list):
        return empty_sheet()
    sheet.setdefault("version", SHEET_VERSION)
    sheet.setdefault("turn", 0)
    sheet.setdefault("active", "")
    return sheet


def has_content(sheet: dict | None) -> bool:
    if not sheet:
        return False
    return any(m.get("facts") or m.get("judgments") or m.get("sections") or m.get("outputs")
               for m in sheet.get("matters", []))


def _norm(s: str) -> str:
    """Lowercase, keep letters and digits only - for 'is this value written in
    the source' checks that survive spacing, punctuation and markdown."""
    return re.sub(r"[\W_]+", "", (s or "").lower())


def _matter(sheet: dict, mid: str) -> dict | None:
    return next((m for m in sheet["matters"] if m.get("id") == mid), None)


def _new_matter(sheet: dict, label: str, turn: int, mid: str | None = None) -> dict:
    if mid is None:
        n = 1 + max([int(m["id"][1:]) for m in sheet["matters"]
                     if re.fullmatch(r"M\d+", m.get("id", ""))] or [0])
        mid = f"M{n}"
    m = {"id": mid, "label": (label or "").strip()[:160], "turn": turn,
         "facts": [], "sections": [], "judgments": [], "outputs": []}
    sheet["matters"].append(m)
    # Keep the general bucket plus the most recent client matters.
    client = [x for x in sheet["matters"] if x["id"] != GENERAL_ID]
    if len(client) > MAX_MATTERS:
        drop = client[0]["id"]
        sheet["matters"] = [x for x in sheet["matters"] if x["id"] != drop]
    return m


def apply_delta(sheet: dict, delta: SheetDelta, *, turn: int, user_text: str,
                answer: str, file_text: str = "") -> dict:
    """Apply one turn's change to the sheet. Returns counts for the log.

    The checks that keep the sheet honest live here, in code:
    - a user fact's value must be written in the user's message, a document
      fact's in the document text; otherwise it is dropped;
    - a judgment's name must be written in the answer; otherwise dropped;
    - a correction keeps the old value as history; a silent change is kept
      as a conflict for the agent to ask about.
    """
    stats = {"facts_added": 0, "facts_corrected": 0, "conflicts": 0, "facts_dropped": 0,
             "judgments_added": 0, "judgments_dropped": 0}
    user_n, file_n, ans_n = _norm(user_text), _norm(file_text), _norm(answer)

    target = (delta.matter or "").strip()
    if target.upper() == "NEW" or (target.upper() not in ("NONE", "") and not _matter(sheet, target)
                                   and delta.facts):
        m = _new_matter(sheet, delta.new_matter_label or "Matter", turn)
        sheet["active"] = m["id"]
    elif target.upper() in ("NONE", ""):
        m = _matter(sheet, GENERAL_ID) or _new_matter(sheet, "General questions (not about a client matter)", turn,
                                                       mid=GENERAL_ID)
    else:
        m = _matter(sheet, target)
        if m is None:   # unknown id with nothing to file under it
            m = _matter(sheet, GENERAL_ID) or _new_matter(
                sheet, "General questions (not about a client matter)", turn, mid=GENERAL_ID)
        else:
            sheet["active"] = m["id"]

    for f in delta.facts:
        value, label = (f.value or "").strip(), (f.label or "").strip()
        if not value or not label:
            continue
        src_n = file_n if f.source == "document" else user_n
        if not _norm(value) or _norm(value) not in src_n:
            stats["facts_dropped"] += 1
            log.info("case_sheet_fact_dropped", reason="value not in source", label=label[:60],
                     value=value[:60], source=f.source)
            continue
        fm = m
        if f.matter and f.matter.upper() not in ("NEW", "NONE") and _matter(sheet, f.matter):
            fm = _matter(sheet, f.matter)
        existing = next((x for x in fm["facts"] if _norm(x["label"]) == _norm(label)), None)
        if existing is None:
            fm["facts"].append({"label": label[:80], "value": value[:300], "source": f.source, "turn": turn})
            stats["facts_added"] += 1
        elif _norm(existing["value"]) == _norm(value):
            if f.change == "correction":      # the user confirmed the first value
                existing.pop("conflict", None)
        elif f.change == "correction":
            existing.setdefault("history", []).append(
                {"value": existing["value"], "turn": existing["turn"], "replaced_turn": turn})
            existing.update({"value": value[:300], "source": f.source, "turn": turn})
            existing.pop("conflict", None)
            stats["facts_corrected"] += 1
        else:
            existing["conflict"] = {"value": value[:300], "turn": turn}
            stats["conflicts"] += 1
    if len(m["facts"]) > MAX_FACTS_PER_MATTER:
        m["facts"] = m["facts"][-MAX_FACTS_PER_MATTER:]

    rank = 0
    for j in delta.judgments:
        name = (j.name or "").strip()
        if not name or _norm(name) not in ans_n:
            if name:
                stats["judgments_dropped"] += 1
            continue
        rank += 1
        citation = (j.citation or "").strip()
        if citation and _norm(citation) not in ans_n:
            citation = ""
        m["judgments"].append({"name": name[:200], "citation": citation[:120], "turn": turn, "rank": rank})
        stats["judgments_added"] += 1
    if len(m["judgments"]) > MAX_JUDGMENTS_PER_MATTER:
        m["judgments"] = m["judgments"][-MAX_JUDGMENTS_PER_MATTER:]

    seen = {_norm(s["text"]) for s in m["sections"]}
    for s in delta.sections:
        s = (s or "").strip()
        if s and _norm(s) not in seen:
            m["sections"].append({"text": s[:160], "turn": turn})
            seen.add(_norm(s))
    m["sections"] = m["sections"][-MAX_SECTIONS_PER_MATTER:]

    if delta.output_kind in ("draft", "list", "summary"):
        m["outputs"].append({"turn": turn, "kind": delta.output_kind, "title": (delta.output_title or "").strip()[:160]})
        m["outputs"] = m["outputs"][-MAX_OUTPUTS_PER_MATTER:]

    sheet["turn"] = max(sheet.get("turn", 0), turn)
    return stats


# ---------------------------------------------------------------------------
# Rendering for prompts
# ---------------------------------------------------------------------------

def _fmt_fact(f: dict) -> str:
    src = "stated by the user" if f.get("source") == "user" else "from the uploaded document"
    line = f"- {f['label']}: {f['value']}  [{src}, turn {f['turn']}]"
    for h in f.get("history", []):
        line += (f"  (CORRECTED at turn {h['replaced_turn']}: the earlier value "
                 f"\"{h['value']}\" from turn {h['turn']} is wrong - do not use it)")
    if f.get("conflict"):
        c = f["conflict"]
        line += (f"  (CONFLICT: at turn {c['turn']} the user also gave \"{c['value']}\" without "
                 "saying which is right - ask the user before relying on this fact)")
    return line


def _fmt_matter(m: dict, current: bool) -> str:
    head = ("General questions (not about a client matter)" if m["id"] == GENERAL_ID
            else f"Matter {m['id']}{' (the matter currently being discussed)' if current else ''}: {m.get('label') or ''}")
    lines = [head]
    if m.get("facts"):
        lines.append("Facts:")
        lines += [_fmt_fact(f) for f in m["facts"]]
    if m.get("sections"):
        lines.append("Law applied so far: " + "; ".join(s["text"] for s in m["sections"]))
    if m.get("judgments"):
        lines.append("Judgments cited in earlier answers (in the order each answer listed them):")
        for j in m["judgments"]:
            cit = f", {j['citation']}" if j.get("citation") else ""
            lines.append(f"- turn {j['turn']}, no. {j['rank']}: {j['name']}{cit}")
    if m.get("outputs"):
        lines.append("Delivered earlier: " + "; ".join(
            f"turn {o['turn']} {o['kind']}{(' - ' + o['title']) if o.get('title') else ''}" for o in m["outputs"]))
    return "\n".join(lines)


def format_sheet(sheet: dict | None, only_matter: str = "", limit: int = 0) -> str:
    """Readable sheet. `only_matter`: that matter in full plus the general
    bucket, other matters by label only. `limit`: character budget; past it,
    matters other than the current one shrink to their labels."""
    if not has_content(sheet):
        return ""
    active = sheet.get("active", "")
    focus = only_matter if only_matter and _matter(sheet, only_matter) else ""
    matters = sorted(sheet["matters"], key=lambda m: (m["id"] != (focus or active), m["id"] == GENERAL_ID))

    def render(full_ids: set[str]) -> str:
        parts = []
        for m in matters:
            if m["id"] in full_ids:
                parts.append(_fmt_matter(m, current=(m["id"] == (focus or active))))
            elif m["id"] != GENERAL_ID:
                parts.append(f"Matter {m['id']} (a different matter - its facts do not apply here): {m.get('label') or ''}")
        return "\n\n".join(p for p in parts if p.strip())

    if focus:
        text = render({focus, GENERAL_ID})
    else:
        text = render({m["id"] for m in matters})
    if limit and len(text) > limit:
        text = render({focus or active, GENERAL_ID})
        if len(text) > limit:
            text = text[:limit].rsplit("\n", 1)[0] + "\n[... sheet shortened]"
    return text


def facts_line(sheet: dict | None, only_matter: str = "", limit: int = 1200) -> str:
    """One line of the current matter's current facts, for a fallback query."""
    if not has_content(sheet):
        return ""
    mid = only_matter if only_matter and _matter(sheet, only_matter) else sheet.get("active", "")
    m = _matter(sheet, mid)
    if not m or not m.get("facts"):
        return ""
    line = "; ".join(f"{f['label']}: {f['value']}" for f in m["facts"])
    return line[:limit]


DRAFT_FACTS_HEADER = ("Facts of this matter given earlier by the user "
                      "(use them as stated; do not add facts that are not given):")


def draft_facts_note(sheet: dict | None, query: str, matter: str) -> tuple[str, int]:
    """The matter's current facts that a new-draft request does not already
    contain, as a note to append to it; ("", 0) when none are missing.

    The Drafting agent does not read the case sheet: a draft about the matter
    gets its facts only from the rewritten request. In eval run after2
    (2026-12-07) the rewriter left out the marriage date and the date of
    separation from "Draft the maintenance application.", and the draft said
    "[Date of Marriage]" although the user gave it on turn 1. This puts back,
    in code, every fact the rewriter dropped. Only facts already checked
    against the user's own words (or their uploaded file) are in the sheet;
    facts marked CONFLICT are left out (the user has to say which is right),
    and only the named matter's facts are used, never another client's.
    """
    if not has_content(sheet) or not matter:
        return "", 0
    m = _matter(sheet, matter)
    if not m:
        return "", 0
    q = _norm(query)
    missing = [f for f in m.get("facts", [])
               if not f.get("conflict") and _norm(f.get("value", "")) and _norm(f["value"]) not in q]
    if not missing:
        return "", 0
    return "\n".join([DRAFT_FACTS_HEADER] + [f"- {f['label']}: {f['value']}" for f in missing]), len(missing)


CONVERSATION_BLOCK_HEADER = """## THIS CONVERSATION - THE USER'S MATTER (case sheet)
The user's question is a follow-up in an ongoing conversation. Below are the facts the user has already given in this conversation (or that were read from their uploaded documents), and what earlier answers cited.
Rules for using them:
- These are the user's own facts of the matter. When the question depends on them, use them as given - do not say they are missing from the record, and do not ask the user to repeat them.
- Use the CURRENT value of a corrected fact. Earlier values are shown only as history.
- Never add a fact (a name, date, amount, number or place) that is neither below nor in the user's question. If the answer needs a fact that is not below, or one marked CONFLICT, say what is missing and ask the user for it.
- Facts of a different matter do not apply to the current question.
- The facts below are the user's account, not findings: present them as what the user has stated."""


def conversation_context_block(state: dict) -> str:
    """The block appended to an answering agent's system prompt.

    Empty on a first turn, on a thread with no sheet yet, and when the
    rewriter judged the question to be unrelated to the matter(s) so far
    (followup_kind == 'new_matter') - an unrelated question must not drag
    the earlier matter's facts into its answer.
    """
    sheet = state.get("case_sheet")
    if not has_content(sheet):
        return ""
    if (state.get("followup_kind") or "") == "new_matter":
        return ""
    body = format_sheet(sheet, only_matter=state.get("followup_matter") or "", limit=BLOCK_CHARS)
    if not body:
        return ""
    return CONVERSATION_BLOCK_HEADER + "\n\n" + body


# ---------------------------------------------------------------------------
# Update after a saved turn
# ---------------------------------------------------------------------------

_locks: dict[str, asyncio.Lock] = {}


PENDING_WAIT_S = 10.0


async def wait_for_pending_update(thread_id: str, timeout_s: float = PENDING_WAIT_S) -> bool:
    """Wait (bounded) for this thread's sheet update still running in this
    process, so the next turn reads the sheet with the previous turn in it.
    True when nothing was running or it finished in time; False on timeout
    (the turn then goes on with the older sheet - the recent turns are still
    in the verbatim history).

    Why: an update normally takes 1-2 s and a user takes longer than that to
    read an answer, but a quick follow-up (or an update reading a long draft)
    can overtake it - eval after3 built a draft request from the sheet before
    the previous turn's correction was in it.
    """
    lock = _locks.get(thread_id)
    if lock is None or not lock.locked():
        return True
    t0 = time.perf_counter()
    try:
        await asyncio.wait_for(lock.acquire(), timeout=timeout_s)
    except asyncio.TimeoutError:
        log.warning("case_sheet_wait_timed_out", thread_id=thread_id[:12], timeout_s=timeout_s)
        return False
    lock.release()
    log.info("case_sheet_waited", thread_id=thread_id[:12],
             waited_ms=int((time.perf_counter() - t0) * 1000))
    return True


def sheet_updates_enabled() -> bool:
    """CASE_SHEET=off stops new updates (no deploy needed). Sheets already
    saved are still read; with no updates they stop growing."""
    import os
    return os.getenv("CASE_SHEET", "on").strip().lower() not in ("off", "0", "false", "no")


def file_text_for_sheet(file_context: dict | None) -> str:
    """The text of files attached THIS turn, shortened, for fact extraction.
    Each file is headed by its name; the whole is capped at FILE_CHARS."""
    if not file_context:
        return ""
    parts = []
    for e in (file_context.get("extracted_texts") or []):
        text = (e.get("text") or "").strip()
        if text:
            parts.append(f"[{e.get('name') or e.get('file_name') or 'document'}]\n{text}")
    return "\n\n".join(parts)[:FILE_CHARS]


def _extract_delta_sync(sheet: dict, turn: int, user_text: str, answer: str,
                        file_text: str) -> tuple[SheetDelta, dict]:
    from langchain_core.prompts import ChatPromptTemplate
    from config.prompts import INJECTION_GUARD_PREAMBLE, wrap_untrusted
    from core.clients import get_gemini_flash

    llm = get_gemini_flash(temperature=0.0).with_structured_output(SheetDelta, include_raw=True)
    prompt = ChatPromptTemplate.from_template(INJECTION_GUARD_PREAMBLE + CASE_SHEET_PROMPT)
    sheet_for_model = {k: v for k, v in sheet.items() if k in ("active", "matters")}
    out = (prompt | llm).invoke({
        "sheet": json.dumps(sheet_for_model, ensure_ascii=False),
        "turn": turn,
        "user_text": wrap_untrusted((user_text or "")[:USER_CHARS]),
        "file_text": wrap_untrusted((file_text or "")[:FILE_CHARS]),
        "answer": wrap_untrusted((answer or "")[:ANSWER_CHARS]),
    })
    raw = out.get("raw")
    usage = dict(getattr(raw, "usage_metadata", None) or {})
    usage["model"] = ((getattr(raw, "response_metadata", None) or {}).get("model_name") or "")
    parsed = out.get("parsed")
    if parsed is None:
        raise ValueError(f"case sheet output did not parse: {str(out.get('parsing_error'))[:200]}")
    return parsed, usage


async def update_case_sheet(thread_id: str, turn: int, user_text: str, answer: str,
                            file_text: str = "", store=None) -> bool:
    """Fold one saved turn into the thread's sheet. Never raises.

    Runs after the answer is delivered (the caller fires and forgets it), so
    the user never waits for it. The next turn reads whatever was saved; a
    turn the update has not reached yet is still in the 5-turn verbatim
    history the agents get, so a late update loses nothing.
    """
    if not thread_id or not turn or not (answer or "").strip():
        return False
    if store is None:
        from core.chat_store import chat_store as store
    lock = _locks.setdefault(thread_id, asyncio.Lock())
    try:
        async with lock:
            t0 = time.perf_counter()
            raw, sheet_turn = await store.load_case_sheet(thread_id)
            if sheet_turn >= turn:
                return False
            sheet = parse_sheet(raw)
            # Catch up turns an earlier update missed (failed or still running
            # in another process), oldest first, at most MAX_CATCH_UP. Their
            # stored user text is the rewritten query; a draft edit's rewrite
            # carries the whole earlier draft after a '---' line, which is not
            # the user's words, so it is cut off.
            todo = []
            for n in range(max(sheet_turn + 1, turn - MAX_CATCH_UP), turn):
                row = await store.load_single_turn(thread_id, n)
                if row and (row.get("ai_response") or "").strip():
                    todo.append((n, (row.get("user_query") or "").split("\n\n---\n\n")[0], row["ai_response"], ""))
            todo.append((turn, user_text, answer, file_text))
            ip = op = 0
            stats: dict = {}
            matter = ""
            model = ""
            for n, u, a, ft in todo:
                delta, usage = await asyncio.wait_for(
                    asyncio.to_thread(_extract_delta_sync, sheet, n, u, a, ft),
                    timeout=UPDATE_TIMEOUT_S,
                )
                for k, v in apply_delta(sheet, delta, turn=n, user_text=u, answer=a, file_text=ft).items():
                    stats[k] = stats.get(k, 0) + v
                ip += int(usage.get("input_tokens") or 0)
                op += int(usage.get("output_tokens") or 0)
                model = usage.get("model") or model
                matter = delta.matter
            saved = await store.save_case_sheet(thread_id, json.dumps(sheet, ensure_ascii=False), turn)
            usage = {"model": model}
            try:
                from core.token_tracker import _estimate_cost_usd
                cost = _estimate_cost_usd(usage.get("model") or "gemini-flash", ip, op, 0)
            except Exception:
                cost = 0.0
            log.info("case_sheet_updated", thread_id=thread_id[:12], turn=turn, saved=saved,
                     duration_ms=int((time.perf_counter() - t0) * 1000), tokens=ip + op,
                     cost_usd=round(cost, 6), matter=matter, turns_read=len(todo),
                     matters=len(sheet["matters"]), **stats)
            return saved
    except Exception as e:
        log.warning("case_sheet_update_failed", thread_id=thread_id[:12], turn=turn, error=short_err(e))
        return False
    finally:
        if not lock.locked():
            _locks.pop(thread_id, None)
