"""Bench Research pilot: Gemini fills the draft bail form (lawyer meeting pack
of 8 Dec 2026, Decision 2) for each picked order; code checks every quote and
paragraph. Evaluation only: writes files, never the judgment_facts table.

The model is not set here: BENCH_RESEARCH_MODEL / BENCH_RESEARCH_THINKING_LEVEL
(core/settings.py; defaults gemini-3.5-flash-lite, low), through
core/bench_research_llm.py (no fallback; stops if a response names another model).

Each order is run --runs times (default 3): Gemini 3.x ignores temperature, so
its answers can change from run to run. Output, per model:
    <out>/<model>/run<k>/<n>.json  one run's full record (answers, quotes, paragraphs, usage)
    <out>/<model>/runs.jsonl       one line per order per run, for
                                   `python scripts/judgment_facts_sheet.py runs`
    <out>/<model>/usage.json       tokens and cost of every run file in the folder

    python scripts/bail_form_extract.py --picks picks.json --out runs
    python scripts/bail_form_extract.py --picks picks.json --out runs --only 7,14 --runs 1
    BENCH_RESEARCH_MODEL=gemini-3.8-flash python scripts/bail_form_extract.py --picks picks.json --out runs

picks.json: {"picks": [{"n", "index_key", "record_id", "text", ...}]} (the 9 Dec
pilot's selection_with_text.json). Finished run files are reused, so a stopped
run resumes; a folder holds one model and one extractor version only.
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("EMBEDDING_SERVICE_URL", "http://127.0.0.1:9")

from core import bench_research_llm as BR  # noqa: E402
from core.judgment_facts import EXTRACTOR_VERSION, paragraph_of, quote_in_text  # noqa: E402
from core.judgment_paragraphs import numbered_text, split_paragraphs  # noqa: E402

MAX_OUTPUT_TOKENS = 16384                 # as in the 9 Dec run; thinking tokens count against it
DEFAULT_RUNS = 3

FIELDS = [  # (code, label, allowed answers from the meeting pack, what it records)
    ("bail_type", "Bail type", ["regular", "anticipatory", "cancellation", "suspension_of_sentence"],
     "What the application asks for. regular = bail after arrest (s.439 CrPC / s.483 BNSS, including an appeal "
     "against refusal of bail); anticipatory = pre-arrest bail (s.438 CrPC / s.482 BNSS); cancellation = an "
     "application to cancel bail already granted; suspension_of_sentence = suspension of sentence / bail after "
     "conviction pending appeal (s.389 CrPC / s.430 BNSS)."),
    ("temporary_or_interim", "Temporary or interim", ["yes", "no"],
     "yes if the bail asked for or granted is for a fixed period or only until a date (temporary or interim bail)."),
    ("filed_by", "Filed by", ["accused", "state", "complainant", "victim", "other"],
     "Who brought this application."),
    ("outcome", "Outcome", ["allowed", "dismissed", "partly_allowed", "remanded", "withdrawn", "disposed_other"],
     "What the court did with this application. partly_allowed = granted to some applicants and refused to others, "
     "or only part of the relief; remanded = sent back to the lower court to decide again; withdrawn = withdrawn or "
     "not pressed; disposed_other = disposed of in any other way (for example with liberty to apply again later)."),
    ("result_for_accused", "Result for the accused", ["favourable", "unfavourable", "mixed", "unclear"],
     "Whether the accused got what they wanted (a cancellation application that is dismissed is favourable)."),
    ("custody_months", "Custody period", ["<number of months>"],
     "Time the accused had spent in custody when the order was made, as a whole number of months. If the order "
     "gives only the arrest date, count the months from the arrest to the order date and quote the arrest passage."),
    ("chargesheet_filed", "Chargesheet filed", ["yes", "no", "not_stated"], "Whether the chargesheet had been filed."),
    ("investigation_complete", "Investigation complete", ["yes", "no", "not_stated"],
     "Whether the investigation was complete."),
    ("max_punishment", "Maximum punishment", ["<number of years>", "life", "death"],
     "Maximum punishment for the gravest offence charged. Quote the passage naming the offences; the punishment "
     "itself may come from the law (say so in the note)."),
    ("antecedents", "Criminal antecedents", ["none", "some", "not_stated"], "Other cases against the accused."),
    ("parity", "Parity with co-accused", ["yes", "no", "not_stated"],
     "Whether a co-accused already on bail was relied on."),
    ("trial_delay", "Trial delay", ["yes", "no"], "Whether the court notes delay in the trial."),
    ("risk_raised", "Risk raised", ["none", "tampering_with_evidence", "threat_to_witnesses", "flight", "several"],
     "Risk the prosecution or complainant raised against bail."),
    ("risk_weighed", "How the risk was weighed", ["accepted", "rejected", "handled_by_conditions", "not_discussed"],
     "The court's answer to that risk."),
    ("conditions", "Conditions imposed", ["surety", "reporting", "passport", "area_restriction", "other"],
     "Bail conditions the court set. Give every one that applies, separated by '; '."),
]
EXTRA = ["unclear", "not_stated", "not_applicable"]          # added for the pilot, on every field
NO_QUOTE_NEEDED = {("temporary_or_interim", "no"), ("trial_delay", "no"), ("risk_raised", "none"), ("risk_weighed", "not_discussed")}

FORM = "\n".join(f"- {c} ({label}): {desc} Allowed answers: {', '.join(a)}." for c, label, a, desc in FIELDS)
INSTRUCTIONS = f"""You are reading one order of the Bombay High Court in a bail matter and filling in a fixed form.
Use only the text of this order. Do not use anything you may know about the case from elsewhere.

The order is given with a marker like [¶3] or [¶s2] at the start of each paragraph.

For every field give:
- answer: one of the allowed answers. On any field you may also answer "unclear" (the order does not let you
  tell), "not_stated" (the order does not mention it) or "not_applicable" (the field does not apply to this
  application, for example conditions when bail is refused, or custody for anticipatory bail).
- quote: a passage copied exactly, character for character, from the order that shows the answer: one continuous
  passage of about 5 to 50 words. Do not shorten it with "...", do not join separate passages, do not correct
  spelling, spacing or punctuation, and do not include the [¶] markers. Use null when the answer is "unclear",
  "not_stated" or "not_applicable".
- para: the id inside the marker of the paragraph the quote is in (for [¶3] give "3"), or null.
- fits_form: false when the right answer is not among the allowed answers. Then give the closest allowed answer
  (or "unclear") and say in the note what the right answer would be.
- note: a short note only when needed, else null.

The form:
{FORM}

Also give:
- is_bail_order: false if this order does not decide a bail matter at all.
- summary: one plain sentence saying what the order decided.
- not_in_form: things in this order that the form has no place for. That is an outcome the outcome answers cannot
  express, or a reason the court relied on that no field records (for example the strength of the evidence, a
  special statute's bail bar such as NDPS section 37, health or age, default bail, a successive application, time
  in custody compared with the likely sentence). Each with what (a few words), quote (exact, as above) and para.
  Use an empty list if there is nothing.
"""

_FV = {"type": "OBJECT", "properties": {
    "answer": {"type": "STRING"}, "quote": {"type": "STRING", "nullable": True},
    "para": {"type": "STRING", "nullable": True}, "fits_form": {"type": "BOOLEAN"},
    "note": {"type": "STRING", "nullable": True}},
    "required": ["answer", "quote", "para", "fits_form", "note"]}
SCHEMA = {"type": "OBJECT", "properties": {
    "is_bail_order": {"type": "BOOLEAN"}, "summary": {"type": "STRING"},
    **{c: _FV for c, *_ in FIELDS},
    "not_in_form": {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {
        "what": {"type": "STRING"}, "quote": {"type": "STRING", "nullable": True},
        "para": {"type": "STRING", "nullable": True}}, "required": ["what", "quote", "para"]}}},
    "required": ["is_bail_order", "summary", *[c for c, *_ in FIELDS], "not_in_form"]}

_MARK = re.compile(r"\[¶[^\]]*\]\s*")
_NUM = re.compile(r"^\d+(\.\d+)?$")


def on_form(code, answer):
    allowed = dict((c, a) for c, _, a, _ in FIELDS)[code]
    a = (answer or "").strip().lower()
    if code == "custody_months":
        return bool(_NUM.match(a))
    if code == "max_punishment":
        return bool(_NUM.match(a)) or a in ("life", "death")
    if code == "conditions":
        parts = [p.strip() for p in a.split(";") if p.strip()]
        return bool(parts) and all(p in allowed for p in parts)
    return a in allowed


def check(text, paragraphs, quote):
    """(found, code_para, cleaned_quote): exact match after whitespace normalisation."""
    if not quote:
        return False, None, None
    q = _MARK.sub("", quote).strip()
    if not quote_in_text(q, text):
        return False, None, q
    return True, paragraph_of(q, paragraphs), q


def _same_run_setup(rec: dict, bm, path: str) -> None:
    if (rec.get("model_version"), rec.get("extractor_version")) != (bm.model, EXTRACTOR_VERSION):
        raise SystemExit(f"{path} was written by {rec.get('model_version')} / {rec.get('extractor_version')}, "
                         f"not {bm.model} / {EXTRACTOR_VERSION}: use another --out")


def run_one(client, bm, run_dir: str, p: dict, run: int) -> tuple[dict, bool]:
    """(record, made_a_call). A finished run file is reused."""
    path = os.path.join(run_dir, f"{p['n']:02d}.json")
    if os.path.exists(path):
        rec = json.load(open(path, encoding="utf-8"))
        _same_run_setup(rec, bm, path)
        return rec, False
    text = p["text"]
    paragraphs = split_paragraphs(text)
    prompt = INSTRUCTIONS + "\n\nThe order:\n\n" + numbered_text(text)
    for attempt in range(4):
        try:
            t0 = time.time()
            r = BR.generate(client, prompt, bm=bm, response_schema=SCHEMA, max_output_tokens=MAX_OUTPUT_TOKENS)
            secs = round(time.time() - t0, 1)
            data = json.loads(r.text)
            break
        except Exception as e:
            # Retry the SAME model only on a rate limit, server error, timeout or broken JSON.
            # A missing model, an answer from another model, or a cut-off answer stops the run.
            if attempt == 3 or not (BR.is_transient(e) or isinstance(e, json.JSONDecodeError)):
                raise
            time.sleep(5 * (attempt + 1))
    usage = {**r.usage, "usd": r.usd}
    checked = {}
    for code, *_ in FIELDS:
        fv = data.get(code) or {}
        ans = str(fv.get("answer") or "").strip()
        found, code_para, q = check(text, paragraphs, fv.get("quote"))
        needs_quote = ans.lower() not in EXTRA and (code, ans.lower()) not in NO_QUOTE_NEEDED
        checked[code] = {
            "answer": ans, "on_form": on_form(code, ans), "fits_form": fv.get("fits_form", True),
            "note": fv.get("note"), "quote": q, "quote_found": found, "needs_quote": needs_quote,
            "ai_para": (fv.get("para") or "").replace("¶", "").strip() or None, "para": code_para,
        }
    extras = []
    for item in data.get("not_in_form") or []:
        found, code_para, q = check(text, paragraphs, item.get("quote"))
        extras.append({"what": item.get("what"), "quote": q, "quote_found": found, "para": code_para,
                       "ai_para": (item.get("para") or "").replace("¶", "").strip() or None})
    rec = {"n": p["n"], "index_key": p.get("index_key", "judgments"), "record_id": p["record_id"], "opinion_no": 1,
           "run": run, "extractor_version": EXTRACTOR_VERSION, **r.record(),
           "model_served": r.model_version,     # same as model_version; the 9 Dec report reads this name
           "seconds": secs, "usage": usage, "is_bail_order": data.get("is_bail_order"),
           "summary": data.get("summary"), "fields": checked, "not_in_form": extras, "raw": data}
    os.makedirs(run_dir, exist_ok=True)
    tmp = path + ".tmp"
    json.dump(rec, open(tmp, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    os.replace(tmp, path)
    return rec, True


def runs_line(rec: dict) -> dict:
    """One line of runs.jsonl: what core.judgment_facts_eval.score_runs reads."""
    return {"index_key": rec["index_key"], "record_id": rec["record_id"], "opinion_no": rec.get("opinion_no", 1),
            "n": rec["n"], "model_version": rec["model_version"], "extractor_version": rec["extractor_version"],
            "thinking_level": rec["thinking_level"], "run": rec["run"],
            "answers": {code: v["answer"] for code, v in rec["fields"].items()}}


def write_summary(model_dir: str, bm) -> list[dict]:
    """runs.jsonl and usage.json from every run file in the folder."""
    recs = []
    for path in sorted(glob.glob(os.path.join(model_dir, "run*", "*.json"))):
        if not re.fullmatch(r"run\d+", os.path.basename(os.path.dirname(path))):
            continue
        rec = json.load(open(path, encoding="utf-8"))
        _same_run_setup(rec, bm, path)
        recs.append(rec)
    recs.sort(key=lambda r: (r["n"], r["run"]))
    with open(os.path.join(model_dir, "runs.jsonl"), "w", encoding="utf-8") as fh:
        for rec in recs:
            fh.write(json.dumps(runs_line(rec), ensure_ascii=False) + "\n")
    tot = {k: sum(r["usage"][k] for r in recs) for k in ("input", "output", "thinking")}
    tot["usd"] = round(sum(r["usage"]["usd"] for r in recs), 6)
    json.dump({"extractor_version": EXTRACTOR_VERSION, "model_requested": bm.model,
               "model_version": sorted({r["model_version"] for r in recs}), "thinking_level": bm.thinking_level,
               "orders": len({r["record_id"] for r in recs}), "runs": sorted({r["run"] for r in recs}),
               "calls": len(recs), **tot},
              open(os.path.join(model_dir, "usage.json"), "w"), indent=1)
    return recs


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--picks", required=True, help="picks file with each order's text")
    ap.add_argument("--out", required=True, help="output folder; a subfolder per model is made in it")
    ap.add_argument("--runs", type=int, default=DEFAULT_RUNS, help=f"runs per order (default {DEFAULT_RUNS})")
    ap.add_argument("--only", help="pick numbers, e.g. 7,14")
    args = ap.parse_args(argv)
    if args.runs < 1:
        ap.error("--runs must be at least 1")
    bm = BR.resolve()                                    # BENCH_RESEARCH_MODEL / _THINKING_LEVEL, checked
    model_dir = os.path.join(args.out, bm.model)
    picks = json.load(open(args.picks, encoding="utf-8"))["picks"]
    if args.only:
        want = {int(x) for x in args.only.split(",")}
        picks = [p for p in picks if p["n"] in want]
    client = BR.make_client()
    print("model:", BR.check_available(client, bm), "| thinking level:", bm.thinking_level,
          "| extractor:", EXTRACTOR_VERSION, "| orders:", len(picks), "| runs:", args.runs)
    jobs = [(p, k) for k in range(1, args.runs + 1) for p in picks]
    with ThreadPoolExecutor(max_workers=4) as ex:
        done = list(ex.map(lambda j: run_one(client, bm, os.path.join(model_dir, f"run{j[1]}"), j[0], j[1]), jobs))
    new = [r for r, called in done if called]
    recs = write_summary(model_dir, bm)
    print(f"calls now: {len(new)} (${sum(r['usage']['usd'] for r in new):.4f}) | in folder: {len(recs)} "
          f"(${sum(r['usage']['usd'] for r in recs):.4f}) | answered by:", sorted({r["model_version"] for r in recs}))
    print("next: python scripts/judgment_facts_sheet.py runs", os.path.join(model_dir, "runs.jsonl"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
