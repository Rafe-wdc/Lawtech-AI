"""Blind label sheet for the judgment facts table, and its scorer.

    python scripts/judgment_facts_sheet.py export --out Judgment_Facts_Label_Check.xlsx \
        --record judgments:HCBM010262992025_2025-11-25_8 --record sci_judgments:45058
    python scripts/judgment_facts_sheet.py export --records-file picked.txt --out sheet.xlsx
    python scripts/judgment_facts_sheet.py score sheet.xlsx --extractor-version jf-1 [--json]
    python scripts/judgment_facts_sheet.py runs out/*/runs.jsonl [--sheet sheet.xlsx] [--json]

`export` reads only what identifies each judgment from the search index
(read-only) and writes empty answer cells: no extracted value is on the
sheet. A record is "index_key:record_id" or "index_key:record_id:opinion_no"
(index_key is judgments or sci_judgments); a records file has one per line.

`score` compares a filled sheet with the judgment_facts rows of one
extractor version (Postgres when POSTGRES_URL is set, else
JUDGMENT_FACTS_DB_PATH) and reports each field against its bar: 95% for
outcome and posture, 90% for the other fields.

`runs` scores repeat runs (scripts/bail_form_extract.py --runs N; evaluation
output only, never the judgment_facts table): per model and field, the share
of orders where every run gave the same answer, and, with a filled sheet, the
accuracy of the majority answer. Fields below --min-agreement (default 90%)
are listed.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("EMBEDDING_SERVICE_URL", "http://127.0.0.1:9")

from core.judgment_facts_eval import (  # noqa: E402
    DEFAULT_MIN_AGREEMENT, build_label_sheet, format_report, format_runs_report, load_record_meta, load_runs,
    low_agreement, read_label_sheet, score, score_runs,
)

INDEX_KEYS = ("judgments", "sci_judgments")


def parse_record(spec: str) -> tuple[str, str, int]:
    parts = spec.strip().split(":")
    if len(parts) not in (2, 3) or parts[0] not in INDEX_KEYS or not parts[1]:
        raise ValueError(f"not a record: {spec!r} (expected index_key:record_id[:opinion_no])")
    return (parts[0], parts[1], int(parts[2]) if len(parts) == 3 else 1)


def cmd_export(args) -> int:
    specs = list(args.record or [])
    if args.records_file:
        specs += [ln for ln in Path(args.records_file).read_text(encoding="utf-8").splitlines()
                  if ln.strip() and not ln.lstrip().startswith("#")]
    keys = [parse_record(s) for s in specs]
    if not keys:
        print("no records given", file=sys.stderr)
        return 2
    metas = load_record_meta(keys)
    missing = [f"{m.index_key}:{m.record_id}" for m in metas if not m.court]
    build_label_sheet(metas, args.out)
    print(f"wrote {args.out}: {len(metas)} rows" + (f"; not in the index: {', '.join(missing)}" if missing else ""))
    return 0


def cmd_score(args) -> int:
    from core.judgment_facts_store import make_facts_store
    rows = read_label_sheet(args.sheet)
    store = make_facts_store()
    facts = store.rows(args.extractor_version, records={(k[0], k[1]) for k in (r["key"] for r in rows)},
                       model_version=args.model_version)
    scores = score(rows, facts)
    if args.json:
        print(json.dumps({"extractor_version": args.extractor_version, "model_version": args.model_version,
                          "rows": len(rows),
                          "fields": [s.as_dict() for s in scores.values()]}, indent=1))
    else:
        version = args.extractor_version + (f" ({args.model_version})" if args.model_version else "")
        print(format_report(scores, version, len(rows)))
    return 0


def cmd_runs(args) -> int:
    runs = load_runs(args.runs_file)
    key_rows = read_label_sheet(args.sheet) if args.sheet else None
    scores = score_runs(runs, key_rows)
    if args.json:
        print(json.dumps({"min_agreement": args.min_agreement,
                          "below_min_agreement": low_agreement(scores, args.min_agreement),
                          "models": {m: [s.as_dict() for s in by_field.values()] for m, by_field in scores.items()}},
                         indent=1))
    else:
        print(format_runs_report(scores, args.min_agreement))
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("export", help="write a blind label sheet")
    e.add_argument("--record", action="append", help="index_key:record_id[:opinion_no]")
    e.add_argument("--records-file", help="one record per line")
    e.add_argument("--out", required=True)
    e.set_defaults(fn=cmd_export)
    s = sub.add_parser("score", help="compare a filled sheet with judgment_facts rows")
    s.add_argument("sheet")
    s.add_argument("--extractor-version", required=True)
    s.add_argument("--model-version", help="the model whose rows to score (needed when the version "
                                           "holds rows from more than one model)")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_score)
    r = sub.add_parser("runs", help="agreement (and accuracy) of repeat runs")
    r.add_argument("runs_file", nargs="+", help="runs.jsonl written by scripts/bail_form_extract.py")
    r.add_argument("--sheet", help="filled answer key (optional: without it, agreement only)")
    r.add_argument("--min-agreement", type=float, default=DEFAULT_MIN_AGREEMENT)
    r.add_argument("--json", action="store_true")
    r.set_defaults(fn=cmd_runs)
    args = p.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    raise SystemExit(main())
