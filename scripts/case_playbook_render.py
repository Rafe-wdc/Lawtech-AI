"""Render a playbook and the brief rules as Markdown for the advocate's sign-off.

    python scripts/case_playbook_render.py                       # cheque dishonour, to stdout
    python scripts/case_playbook_render.py --out playbook.md     # write a file
    python scripts/case_playbook_render.py --matter-type cheque_dishonour_ni138

Every line carries its status: CONFIRMED (the advocate's 2026-12-07 words, or a
9 Dec proposal he confirmed on 2026-12-11), DRAFT (ours; he left the cell blank)
or PENDING (a proposal still awaiting his yes). His verbatim answer is shown
next to our reading. No case data is involved; this reads config only.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.case_playbook import Playbook, load_playbook  # noqa: E402
from core.case_rules import Rules, load_rules  # noqa: E402

LABEL = {"confirmed": "CONFIRMED", "draft": "DRAFT", "provisional": "PENDING"}


def _cell(s: object) -> str:
    return str(s if s is not None else "").replace("|", "\\|").replace("\n", " ")


def render(pb: Playbook, rules: Rules) -> str:
    out: list[str] = []
    w = out.append
    w(f"# {pb.title}: playbook for sign-off")
    w("")
    line = f"Answers dated {pb.answers_dated}. Proposal layer dated {pb.proposals_dated}."
    if pb.confirmed_on:
        line += f" Proposals confirmed by {pb.confirmed_by} on {pb.confirmed_on}."
    else:
        line += f" Confirmation due {pb.confirmation_due}."
    w(line)
    w("")
    w("Status key: **CONFIRMED** = your words of 7 Dec, or a 9 Dec proposal you confirmed on 11 Dec; "
      "**DRAFT** = our draft, you left the cell blank; **PENDING** = a proposal still waiting for "
      "your yes or no. Section numbers are references only; the brief quotes statute text only "
      "when it has retrieved it.")
    w("")
    w("## B1. What must be proved")
    w("")
    w("| # | Element (our reading) | Your words (7 Dec) | Status |")
    w("|---|---|---|---|")
    for e in sorted(pb.elements, key=lambda x: x.order):
        w(f"| {e.order} | {_cell(e.text)} | {_cell(e.lawyer_answer or '')} | {LABEL[e.status]} |")
    w("")
    for e in sorted(pb.elements, key=lambda x: x.order):
        extras = [("Flag when", f) for f in e.flags] + [("Note", n) for n in e.notes]
        if not extras:
            continue
        w(f"**Row {e.order} ({e.id})**")
        w("")
        for kind, n in extras:
            w(f"- {kind}: {n.text} [{LABEL[n.status]}" + (f", switch `{n.switch}`" if n.switch else "") + "]")
        w("")
    w("## B2. Documents that prove each row")
    w("")
    w("| Proves row(s) | Document | Who listed it | Often missing | Your words (7 Dec) |")
    w("|---|---|---|---|---|")
    for g in pb.documents:
        rows = ", ".join(str(pb.element(p).order) for p in g.proves)
        first = True
        for d in g.items:
            w(f"| {rows} | {_cell(d.name)} | {'you' if d.status == 'confirmed' else 'our draft'} | "
              f"{'yes' if d.often_missing else ''} | {_cell(g.lawyer_answer) if first else ''} |")
            first = False
    w("")
    w("## B3. Deadlines and what each counts from")
    w("")
    w("Every deadline in the brief shows both the date counted from and the computed date, "
      "and is flagged for you rather than stated (D1 row 1).")
    w("")
    w("| Deadline | Period | Counts from | If the start date is unknown | Your words (7 Dec) | Status |")
    w("|---|---|---|---|---|---|")
    for d in sorted(pb.deadlines, key=lambda x: x.order):
        per = f"{d.period.days} days" if d.period.days else f"{d.period.months} month(s)"
        extra = " ".join(d.service_rules)
        w(f"| {_cell(d.rule)} | {per} | {_cell(d.counts_from)} {_cell(extra)} | {_cell(d.when_unknown)} | "
          f"{_cell(d.lawyer_answer)} | {LABEL[d.status]} |")
    w("")
    w("## B4. Defences")
    w("")
    w("| Defence | Frequency | Status |")
    w("|---|---|---|")
    for d in pb.defences:
        w(f"| {_cell(d.text)} | {d.frequency} | {LABEL[d.status]} |")
    w("")
    w("## B5. What happens next at each stage")
    w("")
    w("| Stage | Next actions (our reading) | Your words (7 Dec) | Status |")
    w("|---|---|---|---|")
    for s in sorted(pb.stages, key=lambda x: x.order):
        w(f"| {_cell(s.name)} | {_cell('; '.join(s.next_actions))} | {_cell(s.lawyer_answer)} | {LABEL[s.status]} |")
    w("")
    w("## C1. Brief sections, in reading order")
    w("")
    w("| # | Section | Holds | Your words (7 Dec) | Placement |")
    w("|---|---|---|---|---|")
    for s in rules.sections_in_order():
        place = s.placement + (" (collapsed)" if s.collapsed else "")
        if s.rank:
            place += f", rank {s.rank}"
        if s.placement_pending_confirmation:
            place += ", PLACEMENT PENDING: your cell lost its first word"
        w(f"| {s.position} | {_cell(s.title)} | {_cell(s.holds)} | {_cell(s.lawyer_answer)} | {place} |")
    p = rules.section("parties")
    w(f"| - | {p.title} | {_cell(p.holds)} | {_cell(p.lawyer_answer)} | folded into {', '.join(p.folded_into)} |")
    w("")
    w("## D1. What the brief may state, must only flag, and must never say")
    w("")
    w("| # | Situation | Example | Rule | Condition |")
    w("|---|---|---|---|---|")
    for r in sorted(rules.statement_rules, key=lambda x: x.row):
        w(f"| {r.row} | {_cell(r.situation)} | {_cell(r.example)} | **{r.mode.upper()}** | {_cell(', '.join(r.requires))} |")
    w("")
    w("## D3. Fixed phrases")
    w("")
    for k, v in rules.phrases.items():
        w(f"- `{k}`: \"{v}\"")
    w(f"- Never for an absent document: {', '.join(repr(x) for x in rules.never_say_absent_as)}")
    w("")
    w("## E1. Who may approve or reject")
    w("")
    w("| Suggestion | Approve | Approve if filing or deadline | Reject | Your words (7 Dec) |")
    w("|---|---|---|---|---|")
    for a in rules.approvals:
        w(f"| {a.kind} | {', '.join(a.approve)} | {', '.join(a.approve_if_filing_or_deadline or []) or 'same'} | "
          f"{', '.join(a.reject)} | {_cell(a.lawyer_answer)} |")
    w("")
    pending = rules.pending_switches()
    w("## Switches from the proposal layer of 9 Dec" + (" (pending your confirmation)" if pending else ""))
    w("")
    w("Each line is one switch. We build with the value shown; a \"no\" from you changes the value, "
      "nothing else.")
    w("")
    w("| Switch | Built with | Decided | What it means | If you say no |")
    w("|---|---|---|---|---|")
    for sid, sw in rules.provisional.items():
        val = sw.value if not isinstance(sw.value, list) else f"{len(sw.value)} items"
        decided = f"{sw.decided_by}, {sw.decided_on}" if sw.status == "confirmed" else "PENDING"
        w(f"| `{sid}` | {_cell(val)} | {_cell(decided)} | {_cell(sw.description)} | {_cell(sw.if_no)} |")
    w("")
    w(f"*{rules.phrases['brief_footer']}*")
    return "\n".join(out) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--matter-type", default="cheque_dishonour_ni138")
    ap.add_argument("--out", default=None, help="write here instead of stdout")
    a = ap.parse_args(argv)
    pb = load_playbook(a.matter_type)
    if pb is None:
        print(f"no playbook for matter type {a.matter_type!r}", file=sys.stderr)
        return 2
    text = render(pb, load_rules())
    if a.out:
        Path(a.out).write_text(text, encoding="utf-8")
        print(f"wrote {a.out}")
    else:
        sys.stdout.buffer.write(text.encode("utf-8"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
