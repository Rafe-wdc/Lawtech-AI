"""Brief generation: evidence in, stored brief + pending suggestions out.

``run_brief_job(job, store=, s3=)`` is the worker entry for job type
``brief``. Steps:

1. load the case and its documents; read every ready document's sidecar
   (``text_key``) from S3 into pack lines (duplicates are listed, not re-read);
2. build the evidence pack under ``CASE_BRIEF_MAX_INPUT_CHARS`` and the
   prompt from the rules + the matter type's playbook;
3. one guarded model call (``core/case_brief_llm.py``);
4. the filter (``core/case_brief_filter.py``) grounds every cite, applies the
   D1 / D3 rules, runs the deadline arithmetic, extracts suggestions;
5. put the advocate's earlier choices on conflicts the new brief still shows,
   store the brief (sections, checks, usage) as ``ready`` and upsert the
   suggestions as ``pending`` (E2: a key already decided keeps its decision; a
   pending one this brief no longer raises is closed).

A model, parse or storage failure marks the brief ``failed`` with a code the
advocate can see; nothing is quietly substituted. The job may be retried on
transient errors (the worker decides from ``BriefJobError.permanent``).

Logging rule: case, brief and document ids, counts and durations only.
"""
from __future__ import annotations

import json
import time
from datetime import date
from typing import Any, Callable, Optional

from core.case_brief_filter import apply_filter
from core.case_brief_llm import BriefLLMResult, BriefModelError, BriefParseError, call_brief_model, resolve_model
from core.case_brief_prompt import Pack, build_pack, build_prompt
from core.case_deadlines import apply_choices, india_today
from core.case_ingest import parse_sidecar
from core.case_playbook import load_playbook
from core.case_rules import load_rules
from core.case_s3 import text_key
from core.logger import get_logger, short_err

log = get_logger("CaseBrief")

MAX_SIDECAR_BYTES = 64 * 1024 * 1024          # a sidecar larger than this is cut, not loaded whole

# Statute retrieval hook (D1 row 4): returns {provision: text} for provisions
# whose text was retrieved, or None/{} when nothing was. Left as a hook so the
# brief never quotes statute text from the model; wiring to the legislation
# index is a separate change.
StatuteLookup = Callable[[list[str], dict], Optional[dict[str, str]]]


class BriefJobError(Exception):
    """A brief that cannot be produced. ``permanent`` decides retry vs fail."""

    def __init__(self, code: str, detail: str = "", permanent: bool = True):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code, self.detail, self.permanent = code, (detail or "")[:200], permanent


# ----------------------------------------------------------------- evidence

def collect_evidence(case_id: str, documents: list[dict], s3, *, max_chars: int) -> Pack:
    """Read the sidecars of the documents that have one and build the pack.
    A sidecar that cannot be read turns its document into a "no readable text"
    entry with the reason in the inventory (the brief still runs)."""
    sidecars: dict[str, list[dict]] = {}
    docs_out: list[dict] = []
    for d in documents:
        d = dict(d)
        if d.get("status") == "ready" and d.get("text_key"):
            try:
                raw = s3.get_bytes(d["text_key"])
                if len(raw) > MAX_SIDECAR_BYTES:
                    raw = raw[:MAX_SIDECAR_BYTES].rsplit(b"\n", 1)[0]
                sidecars[d["doc_id"]] = parse_sidecar(raw)
            except Exception as e:                       # noqa: BLE001 - listed, not fatal
                log.warning("Sidecar unreadable for brief", case=case_id[:8], doc=d["doc_id"][:8],
                            error=short_err(e))
                d["status"] = "failed"
        docs_out.append(d)
    return build_pack(docs_out, sidecars, max_chars=max_chars)


# -------------------------------------------------------------- generation

def generate_brief(case: dict, pack: Pack, *, today: Optional[date] = None, llm: Optional[Callable] = None,
                   statute_lookup: Optional[StatuteLookup] = None, client=None) -> dict:
    """Prompt -> model -> filter. ``llm(prompt) -> BriefLLMResult`` can be
    injected for tests; the default is the guarded Gemini call."""
    rules = load_rules()
    playbook = load_playbook(case.get("matter_type"))
    today = today or india_today()
    prompt = build_prompt(case=case, rules=rules, playbook=playbook, pack=pack, today=today)
    t0 = time.monotonic()
    try:
        result: BriefLLMResult = llm(prompt) if llm else call_brief_model(prompt, client=client)
    except BriefModelError as e:
        raise BriefJobError("model_error", str(e), permanent=True) from e
    except BriefParseError as e:
        raise BriefJobError("model_output_invalid", str(e), permanent=False) from e
    except Exception as e:                                 # noqa: BLE001 - SDK / network after retries
        raise BriefJobError("model_unavailable", short_err(e), permanent=False) from e
    statute_texts = None
    if statute_lookup is not None:
        try:
            provs = [l.provision for l in result.draft.applicable_law]
            statute_texts = statute_lookup(provs, case) or None
        except Exception as e:                             # noqa: BLE001 - references stay references
            log.warning("Statute lookup failed; law kept as references", error=short_err(e))
    filtered = apply_filter(result.draft, pack=pack, rules=rules, playbook=playbook, today=today,
                            statute_texts=statute_texts)
    meta = {
        "playbook_id": playbook.id if playbook else None,
        "matter_type": case.get("matter_type"),
        "model_requested": result.model_requested, "model_version": result.model_version,
        "thinking_level": result.thinking_level, "attempts": result.attempts,
        "finish_reason": result.finish_reason, "response_id": result.response_id,
        "usage": result.usage, "usd": result.usd, "chars_in": pack.chars, "prompt_chars": len(prompt),
        "documents_used": [{"doc_id": d.doc_id, "label": d.label, "pages": d.page_count,
                            "included_chars": d.included_chars, "unread_pages": d.unread_pages}
                           for d in pack.docs],
        "documents_not_read": [x["doc_id"] for x in pack.not_extracted],
        "unread_pages_total": pack.unread_pages_total,
        "today": today.isoformat(), "model_seconds": round(time.monotonic() - t0, 2),
        "footer": filtered["footer"],
        "rules_provenance": dict(rules.provenance),
    }
    log.info("Brief generated", case=str(case.get("case_id", ""))[:8], docs=len(pack.docs),
             chars_in=pack.chars, checks=len(filtered["checks"]), suggestions=len(filtered["suggestions"]),
             usd=result.usd, s=meta["model_seconds"])
    return {"brief": {"sections": filtered["sections"], "deadlines": filtered["deadlines"],
                      "parties": filtered["parties"], "anchors": filtered["anchors"], "footer": filtered["footer"]},
            "checks": filtered["checks"], "suggestions": filtered["suggestions"], "meta": meta}


def run_brief_job(job: dict, *, store, s3, llm: Optional[Callable] = None,
                  statute_lookup: Optional[StatuteLookup] = None, today: Optional[date] = None) -> dict:
    """Worker entry. Marks the brief running, generates, stores. Raises
    ``BriefJobError`` after writing ``failed`` on a permanent error; a
    transient error is raised without the row being failed (the worker
    retries; the row stays ``running`` until then and is failed when the
    attempts run out)."""
    from core import settings as S
    cid = job["case_id"]
    brief_id = (job.get("payload") or {}).get("brief_id") or store.brief_for_job_sync(job["job_id"])
    if not brief_id:
        raise BriefJobError("internal", "brief job without a brief row", permanent=True)
    inputs = store.brief_inputs_sync(cid, brief_id)
    if inputs is None:
        raise BriefJobError("brief_missing", "brief row or case not found", permanent=True)
    case, documents = inputs["case"], inputs["documents"]
    if case.get("status") != "active":
        store.finish_brief_sync(brief_id, cid, status="failed", error_code="case_not_active")
        raise BriefJobError("case_not_active", permanent=True)
    if llm is None:
        try:
            resolve_model()                               # configuration error before any work
        except BriefModelError as e:
            store.finish_brief_sync(brief_id, cid, status="failed", error_code="model_error", error_detail=str(e))
            raise BriefJobError("model_error", str(e), permanent=True) from e
    store.mark_brief_running_sync(brief_id, cid, job["job_id"])
    t0 = time.monotonic()
    pack = collect_evidence(cid, documents, s3, max_chars=int(S.CASE_BRIEF_MAX_INPUT_CHARS))
    if not pack.docs:
        store.finish_brief_sync(brief_id, cid, status="failed", error_code="no_readable_documents")
        raise BriefJobError("no_readable_documents", permanent=True)
    try:
        out = generate_brief(case, pack, today=today, llm=llm, statute_lookup=statute_lookup)
    except BriefJobError as e:
        if e.permanent:
            store.finish_brief_sync(brief_id, cid, status="failed", error_code=e.code, error_detail=e.detail)
        raise
    try:
        brief = apply_choices(out["brief"], store.conflict_choices_sync(cid), load_playbook(case.get("matter_type")),
                              date.fromisoformat(out["meta"]["today"]))
        store.finish_brief_sync(brief_id, cid, status="ready", brief=brief, checks=out["checks"],
                                meta=out["meta"])
        n = store.upsert_suggestions_sync(cid, brief_id, out["suggestions"])
    except Exception as e:                                 # noqa: BLE001 - storage
        raise BriefJobError("storage_error", short_err(e), permanent=False) from e
    log.info("Brief stored", case=cid[:8], brief=brief_id[:8], suggestions_new=n,
             s=round(time.monotonic() - t0, 2))
    return {"brief_id": brief_id, "suggestions_new": n, "checks": len(out["checks"])}


__all__ = ["BriefJobError", "collect_evidence", "generate_brief", "run_brief_job"]
