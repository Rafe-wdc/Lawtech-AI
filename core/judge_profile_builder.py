"""Build a judge's profile: select their judgments, label each one, count.

    select   judgments the judge sat on (tools.shared.judge_tools), with text;
             High Court ones only if the judge's name is on the CORAM/BEFORE
             line or the signature, since the index's judge-names field also
             lists judges who are only mentioned
    label    one AI call per judgment (Gemini Flash, structured output)
    check    code checks every label: the quoted result sentence must be in
             the text, and the winner must fit the outcome
    store    labels are stored per judgment (core.judge_store), so a build
             can stop and resume, and a judgment shared by two judges on a
             bench is read once
    count    per case type: decided, filer won, other side won, ...

The probability model is a later step; this module only produces the
labelled data and the counts.
"""

from __future__ import annotations

import asyncio
import random
import re
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from config.judge_persona_prompts import LABEL_PROMPT
from core.judge_profile_schema import (
    LABEL_VERSION, NOT_A_DECISION, WINNERS_FOR_OUTCOME, JudgmentLabel, LabelCheck, StoredLabel,
)
from core.judge_registry import Judge, normalize_name
from core.logger import get_logger

log = get_logger("JudgeProfile")

HEAD_CHARS = 15000              # parties, facts, the question
TAIL_CHARS = 15000              # reasoning's end and the operative order
MIN_CHARS = 800                 # shorter texts are listing / adjournment slips
CONCURRENCY = 6
LABEL_TIMEOUT_S = 150


# ================================================================
# Text
# ================================================================

_APPENDIX_RE = re.compile(r"\bAPPENDIX\b", re.I)


def drop_appendix(text: str) -> str:
    """Cut the list of exhibits Kerala and other High Courts print after the
    signature: it holds no result and can push the operative order out of
    the tail that is sent."""
    for m in reversed(list(_APPENDIX_RE.finditer(text))):
        if m.start() < len(text) * 0.4:
            break
        if re.search(r"\b(?:EXHIBIT|ANNEXURE)\b", text[m.end(): m.end() + 1500], re.I):
            return text[: m.start()].rstrip()
    return text


def prepare_text(text: str, head: int = HEAD_CHARS, tail: int = TAIL_CHARS) -> str:
    """The judgment as sent to the labeller: whole if short, else the start
    and the end, where the facts and the result are."""
    t = re.sub(r"[ \t ]+", " ", text or "")
    t = re.sub(r"\n\s*\n+", "\n\n", t).strip()
    t = drop_appendix(t)
    if len(t) <= head + tail:
        return t
    return f"{t[:head]}\n\n[... middle of the judgment omitted ...]\n\n{t[-tail:]}"


MIN_VOWEL_SHARE = 0.25


def is_readable(text: str) -> bool:
    """False for too little text and for shifted-font text (':3 & %()25('
    for 'WP(C) BEFORE'). English letters are ~38% vowels; shifted text maps
    the common letters to consonants and runs at ~15%."""
    sample = (text or "")[:6000]
    latin = [c for c in sample if c.isascii() and c.isalpha()]
    other = sum(1 for c in sample if c.isalpha() and not c.isascii())
    if other > len(latin):
        return other >= 100                  # Indic script; Gemini reads it
    if len(latin) < 200:
        return False
    vowels = sum(1 for c in latin if c in "aeiouAEIOU")
    return vowels >= len(latin) * MIN_VOWEL_SHARE


# ================================================================
# Did the judge sit? (High Courts)
# ================================================================

# Bombay texts repeat bold headings three times ("CORAMCORAMCORAM : ABHAY S. OKA, J.").
_CORAM_RE = re.compile(r"\b(?:CORAM)+\b\s*:?", re.I)
_BEFORE_RE = re.compile(r"\b(?:PRESENT|BEFORE)+\b\s*:?", re.I)
# where the bench line ends: "Date :", "DATED", "ORAL ORDER", "MONDAY, THE 3RD DAY", "1. Heard"
_BENCH_END_RE = re.compile(
    r"\b(?:DATED?|ORAL|JUDGE?MENT|ORDER|MONDAY|TUESDAY|WEDNESDAY|THURSDAY|FRIDAY|SATURDAY|SUNDAY)+\b"
    r"|(?<![\w.])\d{1,2}\s*\.\s", re.I)
BENCH_LINE_CHARS = 300


def _bench_line_match(head: str) -> tuple[str, bool]:
    """(bench line, whether an end word closed it before BENCH_LINE_CHARS)."""
    m = _CORAM_RE.search(head) or _BEFORE_RE.search(head)
    if not m:
        return "", False
    line = head[m.end(): m.end() + BENCH_LINE_CHARS]
    end = _BENCH_END_RE.search(line, 5)
    return (line[: end.start()], True) if end else (line, False)


def bench_line(head: str) -> str:
    """The text of the first bench line (CORAM, else PRESENT/BEFORE), or ''."""
    return _bench_line_match(head)[0]


def _surnames(judge: Judge) -> set[str]:
    out = set()
    for toks in judge.name_tokens():
        if toks and len(toks[-1]) >= 3:
            out.add(toks[-1])
    return out


# Bench line ends with "and" / "&": the second judge was cut off.
_CUT_LIST_RE = re.compile(r"(?:\band\b|&)\s*[,.]?\s*$", re.I)
# A page header inside the bench line (Gujarat: "... J.R.VORA CR.A/444/2005 2/34").
_PAGE_HEADER_RE = re.compile(r"\b[A-Z]{1,2}/[A-Z][A-Z.]*/\d+/\d{4}\b|\b[A-Z][A-Z.]{1,10}/\d+/\d{4}\b"
                             r"|(?<![\d/])\d{1,3}/\d{1,3}(?![\d/])|\bPage\s+\d+\b", re.I)
# A bench line that names judges ("JUSTICE X", "X, J."), not prose found after "before".
_NAMES_A_JUDGE_RE = re.compile(r"JUSTICE|,\s*(?:A\.?\s*)?(?:C\.?\s*)?J{1,2}\b", re.I)
# "THE CHIEF JUSTICE" with no name after it (Orissa headers).
_UNNAMED_CJ_RE = re.compile(r"CHIEF\s+JUSTICE\s*(?:$|JUSTICE\b|AND\b|&|HON)", re.I)
# Another judgment's heading appended after the signature ("KURIAN JOSEPH & X, JJ. ... JUDGMENT").
_OTHER_HEADING_AFTER_RE = re.compile(r"\bJJ\b\.?.{0,60}\b(?:JUDGMENT|ORDER)\b")
SIGNATURE_CHARS = 1500


def _signed_by(tail: str, names: set[str]) -> bool:
    """A surname in the signature area, not only in the heading of another
    judgment that a PDF carries after the signature (Kerala bundles)."""
    flat = re.sub(r"\s+", " ", tail or "")
    for sn in names:
        for m in re.finditer(r"\b" + re.escape(sn) + r"\b", flat, re.I):
            if not _OTHER_HEADING_AFTER_RE.search(flat[m.end(): m.end() + 120]):
                return True
    return False


def sat_on_bench(text: str, judge: Judge) -> bool:
    """The judge's name on the bench line near the top, or in the signature
    at the end.

    The bench line is the first CORAM line, else the first PRESENT/BEFORE
    line: later ones are usually quoted rulings ("this Court (Coram: J.B.
    Pardiwala, J.) held ..."). The signature counts only when the bench line
    can't settle it: there is none; it says "THE CHIEF JUSTICE" without a
    name (Orissa); or a page header cut a division bench's line short
    (Gujarat). A bench line that names other judges otherwise wins: a name
    near the end is then a citation, or a page of another judgment that the
    PDF carries after the signature (Kerala)."""
    if not text:
        return False
    names = _surnames(judge)
    if not names:
        return True
    line, closed = _bench_line_match(text[:8000])
    if set(normalize_name(line).split()) & names:
        return True
    if not _signed_by(text[-SIGNATURE_CHARS:], names):
        return False
    if not _NAMES_A_JUDGE_RE.search(line):
        return True          # no bench line, or prose after the word "before"
    if _UNNAMED_CJ_RE.search(line):
        return True
    return bool(_CUT_LIST_RE.search(line) or _PAGE_HEADER_RE.search(line) or not closed)


# ================================================================
# Checks
# ================================================================

def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKC", s or "").lower()
    s = s.replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')
    return re.sub(r"[^a-z0-9ऀ-෿]+", " ", s).strip()


QUOTE_RUN_WORDS = 5             # a copied stretch is at least this many words
QUOTE_COVER = 0.8               # share of the quote that must be copied stretches


def quote_in_text(quote: str, text: str) -> bool:
    """Most of the quote is copied from the text. Allows what a faithful
    copy does: '...' between two sentences, a page header the model left
    out mid-sentence, a few dropped words. Rejects a paraphrase."""
    q, t = _norm(quote), _norm(text)
    if not q:
        return False
    if q in t:
        return True
    words = q.split()
    if len(words) < QUOTE_RUN_WORDS:
        return False
    covered, i = 0, 0
    while i < len(words):
        j = i
        while j < len(words) and " ".join(words[i: j + 1]) in t:
            j += 1
        if j - i >= QUOTE_RUN_WORDS:
            covered += j - i
            i = j
        else:
            i += 1
    return covered >= len(words) * QUOTE_COVER


def check_label(label: JudgmentLabel, text: str) -> LabelCheck:
    problems = []
    found = quote_in_text(label.operative_quote, text)
    if not found:
        problems.append("result sentence not found in the text")
    consistent = label.winner in WINNERS_FOR_OUTCOME.get(label.outcome, set())
    if not consistent:
        problems.append(f"winner '{label.winner}' does not fit outcome '{label.outcome}'")
    if label.confidence == "low":
        problems.append("labeller unsure")
    countable = (found and consistent and label.confidence != "low"
                 and label.outcome not in NOT_A_DECISION and label.winner != "unclear")
    return LabelCheck(quote_found=found, consistent=consistent, countable=countable, problems=problems)


# ================================================================
# Label
# ================================================================

def _context(j) -> dict:
    return {"date": j.date, "court": j.court, "title": j.title, "case_no": j.case_no,
            "bench": list(j.bench), "pdf_url": j.pdf_url, "source": j.source}


def _model_name(raw) -> str:
    meta = getattr(raw, "response_metadata", None) or {}
    return meta.get("model_name") or meta.get("model") or ""


def _cost(raw) -> float:
    from core.token_tracker import TokenUsage
    u = TokenUsage()
    u.record("JudgePersona", "label", raw)
    return round(u.cost_usd, 6)


async def label_one(j, llm) -> StoredLabel:
    """Label one judgment (with text). Never raises: failures come back as
    status 'failed' so a build keeps going. Nothing here depends on which
    judge is being profiled, so the label can be shared."""
    base = dict(index_key=j.index_key, db_id=j.db_id, **_context(j))
    text = j.text or ""
    if len(text) < MIN_CHARS:
        return StoredLabel(**base, status="skipped", skip_reason="too short")
    if not is_readable(text):
        return StoredLabel(**base, status="skipped", skip_reason="unreadable text")
    body = prepare_text(text)
    prompt = LABEL_PROMPT.format(court=j.court or "?", date=j.date or "?", title=j.title or "?",
                                 case_no=j.case_no or "?", text=body)
    structured = llm.with_structured_output(JudgmentLabel, include_raw=True)
    cost, model, last_err = 0.0, "", ""
    for attempt in (1, 2):
        try:
            out = await asyncio.wait_for(structured.ainvoke(prompt), LABEL_TIMEOUT_S)
        except Exception as e:                       # timeout, quota, transport
            last_err = f"{type(e).__name__}: {str(e)[:160]}"
            continue
        raw = out.get("raw")
        cost += _cost(raw)
        model = _model_name(raw) or model
        parsed = out.get("parsed")
        if parsed is not None:
            return StoredLabel(**base, model=model, label=parsed, check=check_label(parsed, text),
                               input_chars=len(body), cost_usd=round(cost, 6))
        last_err = f"unparsed: {str(out.get('parsing_error'))[:160]}"
    log.warning("Judgment label failed", db_id=j.db_id, error=last_err)
    return StoredLabel(**base, model=model, status="failed", skip_reason=last_err,
                       input_chars=len(body), cost_usd=round(cost, 6))


def default_llm():
    from core.clients import get_gemini_flash_planning
    return get_gemini_flash_planning(temperature=0.0, max_output_tokens=4096)


# ================================================================
# Select
# ================================================================

TEXT_BATCH = 100
SELECT_MAX_DOCS = 200000        # metadata only; S. Muralidhar alone has ~30k High Court records


def fetch_texts(index_key: str, ids: list[str], es=None) -> dict[str, str]:
    """Full text for the given ids of one index."""
    from core.judge_registry import LAYOUTS
    from tools.shared.judge_tools import REQUEST_TIMEOUT_S, _client
    es = _client(es)
    lay = LAYOUTS[index_key]
    out: dict[str, str] = {}
    for k in range(0, len(ids), TEXT_BATCH):
        chunk = ids[k: k + TEXT_BATCH]
        body = {"size": len(chunk), "query": {"ids": {"values": chunk}}, "_source": [lay.text_field]}
        hits = es.search(index=lay.index, body=body, request_timeout=REQUEST_TIMEOUT_S)["hits"]["hits"]
        for h in hits:
            out[str(h["_id"])] = (h.get("_source") or {}).get(lay.text_field) or ""
    return out


@dataclass
class Selection:
    judgments: list                     # JudgeJudgment, with text
    found: int = 0                      # all bench judgments before sampling
    not_on_bench: list = field(default_factory=list)   # HC: name only mentioned


def select_judgments(judge: Judge, *, sample: int | None = None, seed: int = 0,
                     index_keys: tuple[str, ...] | None = None, year_from: int | None = None,
                     year_to: int | None = None, es=None) -> Selection:
    """The judgments the judge sat on, with text; a seeded random sample of
    them if `sample` is set. High Court ones whose CORAM/BEFORE line and
    signature don't name the judge are set aside (see sat_on_bench)."""
    from tools.shared.judge_tools import fetch_judge_judgments, set_authorship
    meta = fetch_judge_judgments(judge, year_from=year_from, year_to=year_to, max_docs=SELECT_MAX_DOCS, es=es)
    if index_keys:
        meta = [j for j in meta if j.index_key in index_keys]
    found = len(meta)
    if sample is not None and sample < len(meta):
        meta = random.Random(seed).sample(meta, sample)
    by_index: dict[str, list] = defaultdict(list)
    for j in meta:
        by_index[j.index_key].append(j)
    for index_key, js in by_index.items():
        texts = fetch_texts(index_key, [j.db_id for j in js], es=es)
        for j in js:
            j.text = texts.get(j.db_id, "")
    keep, off = [], []
    for j in meta:
        if j.index_key == "judgments" and len(j.text or "") >= MIN_CHARS and not sat_on_bench(j.text, judge):
            off.append(j)
            continue
        set_authorship(j, judge)
        keep.append(j)
    keep.sort(key=lambda j: (j.date or "", j.db_id))
    return Selection(judgments=keep, found=found, not_on_bench=off)


# ================================================================
# Label run
# ================================================================

# Average measured on 12 Nov trial runs (gemini-3.8-flash, thinking low)
EST_COST_USD = {"sci_judgments": 0.005, "judgments": 0.003}
DEFAULT_MAX_COST_USD = 5.0


@dataclass
class RunStats:
    selected: int = 0
    already_labelled: int = 0
    labelled: int = 0
    skipped: int = 0
    failed: int = 0
    not_run: int = 0                    # left when the cost cap was reached
    cost_usd: float = 0.0
    seconds: float = 0.0


def estimate_cost(judgments) -> float:
    return round(sum(EST_COST_USD.get(j.index_key, 0.005) for j in judgments), 2)


async def label_judgments(judgments, *, llm=None, store=None, concurrency: int = CONCURRENCY,
                          max_cost_usd: float | None = DEFAULT_MAX_COST_USD,
                          progress=None) -> tuple[dict[tuple[str, str], StoredLabel], RunStats]:
    """Label every judgment not already labelled under this LABEL_VERSION
    (failed ones are tried again). Each label is stored as soon as it is
    made, so an interrupted run resumes where it stopped. Stops starting
    new calls once max_cost_usd is spent."""
    import time
    from core.judge_store import judge_store
    store = store or judge_store
    llm = llm or default_llm()
    t0 = time.monotonic()
    keys = [(j.index_key, j.db_id) for j in judgments]
    have = await store.aget_labels(keys)
    stats = RunStats(selected=len(judgments))
    todo = []
    for j, k in zip(judgments, keys):
        if k in have and have[k].status != "failed":
            stats.already_labelled += 1
        else:
            todo.append(j)
    sem = asyncio.Semaphore(concurrency)
    done = 0

    async def one(j):
        nonlocal done
        async with sem:
            if max_cost_usd is not None and stats.cost_usd >= max_cost_usd:
                stats.not_run += 1
                return
            r = await label_one(j, llm)
            stats.cost_usd += r.cost_usd
            await store.asave_labels([r])
            have[(r.index_key, r.db_id)] = r
            if r.status == "labelled":
                stats.labelled += 1
            elif r.status == "skipped":
                stats.skipped += 1
            else:
                stats.failed += 1
            done += 1
            if progress:
                progress(done, len(todo), stats)

    await asyncio.gather(*[one(j) for j in todo])
    stats.cost_usd = round(stats.cost_usd, 4)
    stats.seconds = round(time.monotonic() - t0, 1)
    return {k: have[k] for k in keys if k in have}, stats


# ================================================================
# Count
# ================================================================

def _valid_iso(s: str | None) -> str | None:
    if not s or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return None
    y = int(s[:4])
    return s if 1950 <= y <= 2100 else None


def decided_on(s: StoredLabel) -> str | None:
    """The judgment's date. Supreme Court index dates are reliable; High
    Court ones are not (years like 1944 on 2022 orders), so there the date
    written in the judgment wins."""
    index_date = _valid_iso(s.date)
    text_date = _valid_iso(s.label.judgment_date_in_text) if s.label else None
    if s.index_key == "sci_judgments":
        return index_date or text_date
    return text_date or index_date


def _side_counts() -> dict:
    return {"decided": 0, "filer": 0, "other_side": 0, "partly": 0}


def aggregate(judge: Judge, selection: Selection, labels: dict[tuple[str, str], StoredLabel],
              *, run: RunStats | None = None) -> dict:
    """Counts for the profile. Only countable labels (result sentence
    found, winner fits the outcome, not low confidence, a real decision)
    enter the win counts; the rest are counted by reason."""
    by_type: dict[str, dict] = {}
    statuses, skips, review = Counter(), Counter(), []
    years: list[int] = []
    wrote = 0
    for j in selection.judgments:
        s = labels.get((j.index_key, j.db_id))
        if s is None:
            statuses["not labelled"] += 1
            continue
        statuses[s.status] += 1
        if s.status == "skipped":
            skips[s.skip_reason] += 1
        if s.status != "labelled" or s.label is None:
            continue
        L, c = s.label, s.check
        t = by_type.setdefault(L.case_type, {"labelled": 0, "outcomes": Counter(), **_side_counts(),
                                             "by_filer_kind": {}})
        t["labelled"] += 1
        t["outcomes"][L.outcome] += 1
        if c is None or not c.countable:
            if c is not None and c.problems:
                review.append({"index_key": s.index_key, "db_id": s.db_id, "title": s.title,
                               "problems": c.problems})
            continue
        t["decided"] += 1
        win = L.winner if L.winner in ("filer", "other_side") else "partly"
        t[win] += 1
        fk = t["by_filer_kind"].setdefault(L.filer.kind, _side_counts())
        fk["decided"] += 1
        fk[win] += 1
        d = decided_on(s)
        if d:
            years.append(int(d[:4]))
        if j.is_author:
            wrote += 1
    for t in by_type.values():
        t["outcomes"] = dict(t["outcomes"].most_common())
    return {
        "judge_id": judge.judge_id, "name": judge.name, "courts": list(judge.courts),
        "status": judge.status, "verified": judge.verified,
        "label_version": LABEL_VERSION, "profile_status": "labelled",
        "judgments_found": selection.found, "judgments_selected": len(selection.judgments),
        "not_on_bench": len(selection.not_on_bench),
        "labels": dict(statuses), "skipped": dict(skips),
        "decided": sum(t["decided"] for t in by_type.values()),
        "decided_and_wrote": wrote,
        "years": [min(years), max(years)] if years else None,
        "case_types": dict(sorted(by_type.items(), key=lambda kv: -kv[1]["decided"])),
        "needs_review": review[:200],
        "cost_usd": round(sum(s.cost_usd for s in labels.values()), 4),
        "last_run": run.__dict__ if run else None,
    }
