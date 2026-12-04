"""The person-checked label sample (step-2 gate: at least 90% of "who won"
labels right on two Supreme Court judges).

    python scripts/eval_judge_labels.py export --judge sc-kurian-joseph --judge sc-mr-shah \
        --sample 50 --seed 1 --index sci_judgments --out Judge_Label_Check.xlsx
    python scripts/eval_judge_labels.py score Judge_Label_Check.xlsx      (or a CSV saved from it)

`export` selects the same seeded sample `build_judge_profile.py build`
would, labels any judgment not yet labelled (cost-capped), and writes a
workbook for lawyers: one row per judgment with the AI's reading and yellow
cells for their verdict. `score` reads the filled workbook back.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import math
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("EMBEDDING_SERVICE_URL", "http://127.0.0.1:9")

from core.judge_profile_builder import (  # noqa: E402
    DEFAULT_MAX_COST_USD, label_judgments, select_judgments,
)
from core.judge_registry import load_registry  # noqa: E402

GATE = 0.90

CASE_TYPE_WORDS = {
    "bail_regular": "Regular bail", "bail_anticipatory": "Anticipatory bail",
    "bail_cancellation": "Cancellation of bail", "suspension_of_sentence": "Suspension of sentence",
    "criminal_appeal_conviction_or_acquittal": "Criminal appeal (conviction / acquittal)",
    "criminal_quashing": "Quashing (FIR / complaint)", "cheque_bounce": "Cheque bounce (s.138 NI Act)",
    "criminal_other": "Criminal, other", "matrimonial_family": "Matrimonial / family",
    "property_civil": "Property / civil suit", "landlord_tenant": "Landlord-tenant",
    "contract_commercial": "Contract / commercial", "arbitration": "Arbitration",
    "motor_accident": "Motor accident claim", "insurance_consumer": "Insurance / consumer",
    "banking_recovery": "Banking / recovery / SARFAESI", "company_insolvency": "Company / insolvency",
    "intellectual_property": "Intellectual property", "civil_other": "Civil, other",
    "service_employment": "Service / employment", "labour_industrial": "Labour / industrial",
    "tax": "Tax", "land_acquisition": "Land acquisition", "education_admission": "Education / admission",
    "election": "Election", "environment": "Environment", "constitutional_pil": "Constitutional / PIL",
    "contempt": "Contempt", "transfer_or_procedural": "Transfer / procedural",
    "writ_administrative_other": "Writ, administrative other", "other": "Other",
}
OUTCOME_WORDS = {
    "allowed": "Allowed (filer got what they asked)", "partly_allowed": "Partly allowed",
    "dismissed": "Dismissed (filer's request refused)", "remanded": "Remanded (sent back)",
    "disposed_with_directions": "Disposed of with directions", "withdrawn": "Withdrawn",
    "infructuous_or_abated": "Infructuous / abated", "settled": "Settled",
    "mixed": "Connected cases decided differently", "not_final": "Not final (interim / adjourned)",
    "unclear": "Unclear",
}
KIND_WORDS = {
    "state_or_government": "State / government", "public_body_or_psu": "Public body / PSU",
    "accused": "Accused", "complainant_or_victim": "Complainant / victim",
    "private_individual": "Individual", "company_or_business": "Company / business",
    "employee": "Employee", "employer": "Employer", "landlord": "Landlord", "tenant": "Tenant",
    "insurer": "Insurer", "bank_or_lender": "Bank / lender", "borrower": "Borrower", "other": "Other",
}
VERDICTS = ("Yes", "No", "Can't tell")
TRUE_WINNER = ("Filer", "Other side", "Partly each", "Neither (withdrawn / not decided)")

COLUMNS = [  # (header, width, fill-in?)
    ("#", 5, False), ("Judge", 14, False), ("Case", 34, False), ("Case no.", 16, False),
    ("Date", 11, False), ("Judgment PDF", 14, False),
    ("Who filed (appellant / petitioner)", 26, False), ("Other side", 24, False),
    ("AI: case type", 18, False), ("AI: result", 20, False), ("AI: who won", 26, False),
    ("AI: sentence it relied on", 50, False), ("AI: summary", 46, False), ("Automatic check", 18, False),
    ("Is 'who won' right?  (fill in)", 14, True), ("If not: who really won?  (fill in)", 18, True),
    ("Is 'result' right?  (fill in)", 13, True), ("Notes  (fill in)", 30, True),
    ("index", 8, False), ("id", 10, False),
]


def _winner_words(L) -> str:
    return {"filer": f"{L.filer.name} (who filed)", "other_side": f"{L.other_side.name} (other side)",
            "partly": "Partly each", "neither": "Neither (withdrawn / not decided)",
            "unclear": "Can't tell"}[L.winner]


def _check_words(s) -> str:
    if s.status != "labelled":
        return f"{s.status}: {s.skip_reason}"
    if s.check is None:
        return ""
    return "OK" if not s.check.problems else "; ".join(s.check.problems)


def cmd_export(args) -> int:
    from openpyxl import Workbook
    from openpyxl.formatting.rule import FormulaRule
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.worksheet.datavalidation import DataValidation

    reg = load_registry()
    rows = []
    for jid in args.judge:
        judge = reg.get(jid)
        sel = select_judgments(judge, sample=args.sample, seed=args.seed,
                               index_keys=tuple(args.index) if args.index else None)
        labels, stats = asyncio.run(label_judgments(sel.judgments, max_cost_usd=args.max_cost))
        print(f"{judge.name}: {len(sel.judgments)} selected; new labels {stats.labelled}, "
              f"skipped {stats.skipped}, failed {stats.failed}, ${stats.cost_usd}")
        for j in sel.judgments:
            s = labels.get((j.index_key, j.db_id))
            if s is None or s.status != "labelled" or s.label is None:
                continue                      # nothing for a person to check
            rows.append((judge, j, s))

    F = "Arial"
    base, bold = Font(name=F, size=10), Font(name=F, size=10, bold=True)
    head = Font(name=F, size=10, bold=True, color="FFFFFF")
    link = Font(name=F, size=10, color="1155CC", underline="single")
    grey_font = Font(name=F, size=9, color="808080")
    HEAD, FILLH = PatternFill("solid", fgColor="1D5C63"), PatternFill("solid", fgColor="B8860B")
    YELLOW, FLAG = PatternFill("solid", fgColor="FFF2CC"), PatternFill("solid", fgColor="FCE5CD")
    thin = Side(style="thin", color="D0D0D0")
    box = Border(left=thin, right=thin, top=thin, bottom=thin)
    wrap = Alignment(wrap_text=True, vertical="top")

    wb = Workbook()
    how = wb.active
    how.title = "How to check"
    ws = wb.create_sheet("Label check")

    # ---- Label check
    for c, (h, w, fill_in) in enumerate(COLUMNS, start=1):
        cell = ws.cell(row=1, column=c, value=h)
        cell.font, cell.border = head, box
        cell.alignment = Alignment(wrap_text=True, vertical="center")
        cell.fill = FILLH if fill_in else HEAD
        ws.column_dimensions[cell.column_letter].width = w
    ws.row_dimensions[1].height = 42
    for i, (judge, j, s) in enumerate(rows, start=2):
        L = s.label
        vals = [i - 1, judge.name, s.title, s.case_no, s.date, "Open PDF" if s.pdf_url else "",
                f"{L.filer.name} ({KIND_WORDS[L.filer.kind]})",
                f"{L.other_side.name} ({KIND_WORDS[L.other_side.kind]})",
                CASE_TYPE_WORDS[L.case_type], OUTCOME_WORDS[L.outcome], _winner_words(L),
                L.operative_quote, L.summary, _check_words(s), None, None, None, None,
                s.index_key, s.db_id]
        for c, v in enumerate(vals, start=1):
            cell = ws.cell(row=i, column=c, value=v)
            cell.font, cell.alignment, cell.border = base, wrap, box
            if COLUMNS[c - 1][2]:
                cell.fill = YELLOW
            elif c == 14 and v != "OK":
                cell.fill = FLAG
            if c >= 19:
                cell.font = grey_font
        if s.pdf_url:
            ws.cell(row=i, column=6).hyperlink = s.pdf_url
            ws.cell(row=i, column=6).font = link
    last = len(rows) + 1
    for rng, opts in ((f"O2:O{last}", VERDICTS), (f"P2:P{last}", TRUE_WINNER),
                      (f"Q2:Q{last}", ("Yes", "No"))):
        dv = DataValidation(type="list", formula1='"' + ",".join(opts) + '"', allow_blank=True)
        ws.add_data_validation(dv)
        dv.add(rng)
    ws.conditional_formatting.add(f"O2:O{last}", FormulaRule(
        formula=['$O2="No"'], fill=PatternFill("solid", fgColor="F4CCCC")))
    ws.freeze_panes = "C2"
    ws.auto_filter.ref = f"A1:R{last}"

    # ---- How to check
    how.column_dimensions["A"].width = 3
    how.column_dimensions["B"].width = 44
    for col in "CDEFG":
        how.column_dimensions[col].width = 13
    lines = [
        ("Label check for the judge persona feature", Font(name=F, size=14, bold=True)),
        ("", base),
        ("Why we need this", bold),
        ("For each past judgment, the AI recorded what kind of case it was, who filed it, and who won. "
         "Predictions will be built from these labels, so before using them we need a lawyer to check a "
         "random sample. At least 90% of the 'who won' answers must be right.", base),
        ("", base),
        ("What to do", bold),
        ("1.  Open the 'Label check' tab. Each row is one judgment, picked at random.", base),
        ("2.  Read 'AI: sentence it relied on' (copied from the judgment) and 'AI: who won'. Open the PDF "
         "if the sentence is not enough.", base),
        ("3.  In the yellow cells choose: Is 'who won' right? (Yes / No / Can't tell). If No, choose who "
         "really won. Then: Is 'result' right? (Yes / No).", base),
        ("4.  Fill 'Checked by' and 'Date' below, save, and send the file back.", base),
        ("", base),
        ("Good to know", bold),
        ("'Who filed' is the appellant or petitioner in this court. In a Supreme Court appeal it is "
         "whoever appealed against the High Court.", base),
        ("'Partly each' means each side got part of what it wanted, e.g. conviction upheld but sentence "
         "reduced.", base),
        ("Orange 'Automatic check' cells mean our own checks found a problem with that label; please "
         "check those rows with extra care.", base),
        ("Yellow cells are for you; please don't change the others.", base),
        ("", base),
        ("Example of a checked row", bold),
    ]
    for r, (text, font) in enumerate(lines, start=1):
        cell = how.cell(row=r, column=2, value=text)
        cell.font, cell.alignment = font, wrap
        if text:
            how.merge_cells(start_row=r, start_column=2, end_row=r, end_column=7)
            if font is base and len(text) > 110:
                how.row_dimensions[r].height = 28 if len(text) < 220 else 42
    ex = [("AI: who won", "State of Madhya Pradesh (other side)"),
          ("AI: sentence it relied on", "the present appeal fails and the same deserves to be dismissed"),
          ("Is 'who won' right?", "Yes"), ("If not: who really won?", ""), ("Is 'result' right?", "Yes"),
          ("Notes", "")]
    r0 = len(lines) + 1
    for k, (h, v) in enumerate(ex):
        how.cell(row=r0 + k, column=2, value=h).font = bold
        vc = how.cell(row=r0 + k, column=3, value=v)
        vc.font = base
        if h in ("Is 'who won' right?", "If not: who really won?", "Is 'result' right?", "Notes"):
            vc.fill = YELLOW
        how.merge_cells(start_row=r0 + k, start_column=3, end_row=r0 + k, end_column=7)

    r = r0 + len(ex) + 1
    how.cell(row=r, column=2, value="Progress (fills in as you go)").font = bold
    hdr = ["Judge", "Rows", "Checked", "Right", "Wrong", "Share right"]
    for k, h in enumerate(hdr):
        c = how.cell(row=r + 1, column=2 + k, value=h)
        c.font, c.border = bold, box
    judges = list(dict.fromkeys(j.name for j, _, _ in rows))
    LC = "'Label check'!"
    for n, name in enumerate(judges + ["All"]):
        rr = r + 2 + n
        crit = f'{LC}$B$2:$B${last},$B{rr},' if name != "All" else ""
        how.cell(row=rr, column=2, value=name).font = base
        f = {
            3: f'=COUNTIF({LC}$B$2:$B${last},$B{rr})' if name != "All" else f"=COUNTA({LC}$B$2:$B${last})",
            4: f'=COUNTIFS({crit}{LC}$O$2:$O${last},"<>")' if crit else f'=COUNTA({LC}$O$2:$O${last})',
            5: f'=COUNTIFS({crit}{LC}$O$2:$O${last},"Yes")' if crit else f'=COUNTIF({LC}$O$2:$O${last},"Yes")',
            6: f'=COUNTIFS({crit}{LC}$O$2:$O${last},"No")' if crit else f'=COUNTIF({LC}$O$2:$O${last},"No")',
        }
        for col, formula in f.items():
            c = how.cell(row=rr, column=col, value=formula)
            c.font, c.border = base, box
        c = how.cell(row=rr, column=7, value=f'=IF(E{rr}+F{rr}=0,"-",E{rr}/(E{rr}+F{rr}))')
        c.font, c.border, c.number_format = bold if name == "All" else base, box, "0%"
    rr = r + 2 + len(judges) + 1
    how.cell(row=rr, column=2, value="Needed to pass: 90% right").font = grey_font
    for k, label in enumerate(["Checked by", "Date"]):
        how.cell(row=rr + 2 + k, column=2, value=label).font = bold
        c = how.cell(row=rr + 2 + k, column=3)
        c.fill, c.border = YELLOW, box
        how.merge_cells(start_row=rr + 2 + k, start_column=3, end_row=rr + 2 + k, end_column=4)

    for sheet in wb.worksheets:
        sheet.page_setup.orientation = "landscape"
        sheet.page_setup.fitToWidth, sheet.page_setup.fitToHeight = 1, 0
        sheet.sheet_properties.pageSetUpPr.fitToPage = True
    ws.print_title_rows = "1:1"
    wb.calculation.fullCalcOnLoad = True
    wb.save(args.out)
    print(f"saved {args.out}: {len(rows)} rows")
    return 0


# ---------------------------------------------------------------------------
# score
# ---------------------------------------------------------------------------

def _read_rows(path: str) -> list[dict]:
    if path.lower().endswith(".csv"):
        raw = Path(path).read_bytes()
        for enc in ("utf-8-sig", "cp1252"):
            try:
                text = raw.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        return list(csv.DictReader(text.splitlines()))
    from openpyxl import load_workbook
    ws = load_workbook(path, read_only=True, data_only=True)["Label check"]
    it = ws.iter_rows(values_only=True)
    hdr = [str(h or "") for h in next(it)]
    return [dict(zip(hdr, ["" if v is None else str(v) for v in row])) for row in it]


def _wilson_low(k: int, n: int, z: float = 1.96) -> float:
    if n == 0:
        return 0.0
    p = k / n
    d = 1 + z * z / n
    centre = p + z * z / (2 * n)
    margin = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return (centre - margin) / d


def cmd_score(args) -> int:
    rows = _read_rows(args.file)
    col = {name.split("  (")[0]: name for name in (rows[0].keys() if rows else [])}
    verdict, true_w = col.get("Is 'who won' right?"), col.get("If not: who really won?")
    result_ok = col.get("Is 'result' right?")
    if not verdict:
        print("no 'Is 'who won' right?' column found")
        return 2
    per: dict[str, dict] = {}
    wrong = []
    for r in rows:
        if not r.get("Judge"):
            continue
        d = per.setdefault(r["Judge"], {"rows": 0, "checked": 0, "right": 0, "wrong": 0, "cant_tell": 0,
                                        "result_right": 0, "result_checked": 0})
        d["rows"] += 1
        v = (r.get(verdict) or "").strip()
        if v:
            d["checked"] += 1
        if v == "Yes":
            d["right"] += 1
        elif v == "No":
            d["wrong"] += 1
            wrong.append({k: r.get(k, "") for k in ("#", "Judge", "Case", "AI: who won", "AI: result",
                                                     "Automatic check", "index", "id")}
                         | {"really": r.get(true_w, ""), "notes": r.get(col.get("Notes", ""), "")})
        elif v:
            d["cant_tell"] += 1
        rv = (r.get(result_ok) or "").strip() if result_ok else ""
        if rv:
            d["result_checked"] += 1
            d["result_right"] += rv == "Yes"
    if not per:
        print("no rows with a judge found")
        return 2
    tot = {k: sum(d[k] for d in per.values()) for k in next(iter(per.values()))}
    print(f"{'judge':18} {'rows':>5} {'checked':>8} {'right':>6} {'wrong':>6} {'share':>7} {'95% low':>8}  result right")
    ok = True
    for name, d in list(per.items()) + [("All", tot)]:
        n = d["right"] + d["wrong"]
        share = d["right"] / n if n else 0.0
        ok &= name == "All" or (n > 0 and share >= GATE)
        print(f"{name:18} {d['rows']:>5} {d['checked']:>8} {d['right']:>6} {d['wrong']:>6} {share:>7.1%} "
              f"{_wilson_low(d['right'], n):>8.1%}  {d['result_right']}/{d['result_checked']}")
    print(f"\ngate (each judge >= {GATE:.0%} right): {'PASS' if ok else 'FAIL'}")
    for w in wrong:
        print(f"  wrong #{w['#']} {w['Judge']}: {w['Case'][:60]} | AI said {w['AI: who won']} "
              f"({w['AI: result']}); really {w['really'] or '?'} | check: {w['Automatic check']} | {w['notes']}")
    if args.json:
        Path(args.json).write_text(json.dumps({"per_judge": per, "all": tot, "wrong": wrong, "pass": ok},
                                              indent=1, ensure_ascii=False), encoding="utf-8")
    return 0 if ok else 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("export")
    e.add_argument("--judge", action="append", required=True)
    e.add_argument("--sample", type=int, default=50)
    e.add_argument("--seed", type=int, default=1)
    e.add_argument("--index", action="append", choices=["sci_judgments", "judgments"])
    e.add_argument("--max-cost", type=float, default=DEFAULT_MAX_COST_USD)
    e.add_argument("--out", required=True)
    e.set_defaults(fn=cmd_export)
    s = sub.add_parser("score")
    s.add_argument("file")
    s.add_argument("--json", help="also write the result here")
    s.set_defaults(fn=cmd_score)
    args = ap.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
