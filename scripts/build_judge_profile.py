"""Label a judge's judgments and build their profile counts.

    python scripts/build_judge_profile.py build sc-kurian-joseph --dry-run
    python scripts/build_judge_profile.py build sc-kurian-joseph --sample 50 --seed 1 --index sci_judgments
    python scripts/build_judge_profile.py build hc-devan-ramachandran --max-cost 40
    python scripts/build_judge_profile.py show sc-kurian-joseph

`build` selects the judgments the judge sat on (registry sources), labels
the ones not yet labelled (one Gemini Flash call each; labels are stored as
they are made, so a stopped run resumes), then counts and stores the
profile. It stops starting new calls at --max-cost (default $5). Labels are
stored in the chat store's database (SQLite locally, Postgres on servers).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("EMBEDDING_SERVICE_URL", "http://127.0.0.1:9")   # no embedding model needed

from core.judge_profile_builder import (  # noqa: E402
    DEFAULT_MAX_COST_USD, aggregate, estimate_cost, label_judgments, select_judgments,
)
from core.judge_registry import load_registry  # noqa: E402


def _select(args, judge):
    return select_judgments(judge, sample=args.sample, seed=args.seed,
                            index_keys=tuple(args.index) if args.index else None,
                            year_from=args.year_from, year_to=args.year_to)


def _print_profile(p: dict) -> None:
    print(f"\n{p['name']} ({', '.join(p['courts'])}; {p['status']}"
          f"{'' if p.get('verified') else '; NOT VERIFIED'})")
    print(f"  bench judgments found {p['judgments_found']}, selected {p['judgments_selected']}, "
          f"name only mentioned {p['not_on_bench']}")
    print(f"  labels {p['labels']}  skipped {p['skipped']}")
    print(f"  decided (counted) {p['decided']}, of which the judge wrote {p['decided_and_wrote']}; "
          f"years {p['years']}; label cost ${p['cost_usd']}")
    print(f"  {'case type':42} {'decided':>7} {'filer':>6} {'other':>6} {'partly':>6}  outcomes")
    for name, t in p["case_types"].items():
        print(f"  {name:42} {t['decided']:>7} {t['filer']:>6} {t['other_side']:>6} {t['partly']:>6}  "
              f"{t['outcomes']}")
    if p["needs_review"]:
        print(f"  needs review: {len(p['needs_review'])} (first 5)")
        for r in p["needs_review"][:5]:
            print(f"    {r['db_id']}  {r['title'][:70]}  {r['problems']}")


def cmd_build(args) -> int:
    from core.judge_store import judge_store
    judge = load_registry().get(args.judge_id)
    if judge is None:
        print(f"unknown judge_id {args.judge_id}")
        return 2
    if not judge.verified:
        print(f"warning: {judge.judge_id} is not verified in the registry")
    sel = _select(args, judge)
    have = judge_store.get_labels([(j.index_key, j.db_id) for j in sel.judgments])
    todo = [j for j in sel.judgments if (j.index_key, j.db_id) not in have
            or have[(j.index_key, j.db_id)].status == "failed"]
    print(f"{judge.name}: {sel.found} bench judgments, {len(sel.judgments)} selected, "
          f"{len(sel.not_on_bench)} set aside (name only mentioned), {len(todo)} to label, "
          f"estimated ${estimate_cost(todo)}")
    if args.dry_run:
        return 0

    def progress(done, total, st):
        if done % 25 == 0 or done == total:
            print(f"  {done}/{total}  labelled {st.labelled} skipped {st.skipped} failed {st.failed} "
                  f"${st.cost_usd:.3f}", flush=True)

    labels, stats = asyncio.run(label_judgments(sel.judgments, concurrency=args.concurrency,
                                                max_cost_usd=args.max_cost, progress=progress))
    print(f"run: {stats.__dict__}")
    profile = aggregate(judge, sel, labels, run=stats)
    profile["selection"] = {"sample": args.sample, "seed": args.seed, "index": args.index,
                            "year_from": args.year_from, "year_to": args.year_to}
    judge_store.save_profile(judge.judge_id, profile)
    _print_profile(profile)
    if stats.not_run:
        print(f"\nstopped at the cost cap: {stats.not_run} judgments not labelled; run again with a "
              f"higher --max-cost to continue")
    return 0


def cmd_show(args) -> int:
    from core.judge_store import judge_store
    p = judge_store.get_profile(args.judge_id)
    if p is None:
        print(f"no profile stored for {args.judge_id}")
        return 1
    if args.json:
        print(json.dumps(p, indent=1, ensure_ascii=False))
    else:
        _print_profile(p)
        print(f"  built {p.get('built_at')}  selection {p.get('selection')}")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build", help="label and count")
    b.add_argument("judge_id")
    b.add_argument("--sample", type=int, help="seeded random sample of this many judgments")
    b.add_argument("--seed", type=int, default=0)
    b.add_argument("--index", action="append", choices=["sci_judgments", "judgments"],
                   help="only this index (repeatable)")
    b.add_argument("--year-from", type=int)
    b.add_argument("--year-to", type=int)
    b.add_argument("--max-cost", type=float, default=DEFAULT_MAX_COST_USD, help="USD cap for new labels")
    b.add_argument("--concurrency", type=int, default=6)
    b.add_argument("--dry-run", action="store_true", help="count and estimate only; no AI calls")
    b.set_defaults(fn=cmd_build)
    s = sub.add_parser("show", help="print a stored profile")
    s.add_argument("judge_id")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_show)
    args = ap.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
