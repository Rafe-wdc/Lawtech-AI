"""Blind label sheet for the judgment facts table, and its scorer.

    python scripts/judgment_facts_sheet.py export --out Judgment_Facts_Label_Check.xlsx \
        --record judgments:HCBM010262992025_2025-11-25_8 --record sci_judgments:45058
    python scripts/judgment_facts_sheet.py export --records-file picked.txt --out sheet.xlsx
    python scripts/judgment_facts_sheet.py score sheet.xlsx --extractor-version jf-1 [--json]

`export` reads only what identifies each judgment from the search index
(read-only) and writes empty answer cells: no extracted value is on the
sheet. A record is "index_key:record_id" or "index_key:record_id:opinion_no"
(index_key is judgments or sci_judgments); a records file has one per line.

`score` compares a filled sheet with the judgment_facts rows of one
extractor version (Postgres when POSTGRES_URL is set, else
JUDGMENT_FACTS_DB_PATH) and reports each field against its bar: 95% for
outcome and posture, 90% for the other fields.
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
    build_label_sheet, format_report, load_record_meta, read_label_sheet, score,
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
    facts = store.rows(args.extractor_version, records={(k[0], k[1]) for k in (r["key"] for r in rows)})
    scores = score(rows, facts)
    if args.json:
        print(json.dumps({"extractor_version": args.extractor_version, "rows": len(rows),
                          "fields": [s.as_dict() for s in scores.values()]}, indent=1))
    else:
        print(format_report(scores, args.extractor_version, len(rows)))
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
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_score)
    args = p.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    raise SystemExit(main())
