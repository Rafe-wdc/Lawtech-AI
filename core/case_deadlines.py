"""Deadline arithmetic for the brief (B3, D1 row 1).

The model never counts days. It extracts anchor dates with a page cite
(``core/case_brief_schema.Anchor``); this module turns them into
``DeadlineRow``s using the playbook's deadlines: the period, which anchor the
rule counts from, the fallback the advocate named for when that anchor is not
in the file, and which later date to check the result against.

Every row is a flag. Every row shows the date counted from and the computed
date (the advocate's B3 answer). A start that came from a fallback anchor or
from an inferred or client-word date is ``computed_uncertain``; a start with
no date at all is ``unknown`` and carries the playbook's ``when_unknown`` line.

Counting: "within N days of X" ends on X + N days; "within N months of X" ends
on the same day-of-month N months on (calendar months, end-of-month clamped).
The first day is excluded by taking X itself as day zero. A derived start
(the complaint window) begins ``offset_days`` after the previous window ends.
"""
from __future__ import annotations

from datetime import date, timedelta
from typing import Any, Iterable, Optional

from dateutil.relativedelta import relativedelta

from core.case_brief_schema import ANCHOR_KINDS, DeadlineRow
from core.case_playbook import Deadline, Playbook

UNCERTAIN = ("inferred", "client_word")


def parse_iso_date(value: Any) -> Optional[date]:
    """'YYYY-MM-DD' -> date; anything else -> None. Never raises."""
    if isinstance(value, date):
        return value
    if not value or not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value.strip()[:10])
    except ValueError:
        return None


def add_period(start: date, *, days: Optional[int] = None, months: Optional[int] = None) -> date:
    if months:
        return start + relativedelta(months=+int(months))
    return start + timedelta(days=int(days or 0))


def index_anchors(anchors: Iterable[dict]) -> dict[str, dict]:
    """First anchor of each known kind that carries a parseable date wins; a
    dated anchor beats an undated one of the same kind."""
    out: dict[str, dict] = {}
    for a in anchors or []:
        kind = (a.get("kind") or "").strip()
        if kind not in ANCHOR_KINDS:
            continue
        d = parse_iso_date(a.get("date"))
        if kind not in out or (d and not parse_iso_date(out[kind].get("date"))):
            out[kind] = {**a, "_date": d}
    return out


def _start(dl: Deadline, anchors: dict[str, dict], rows: dict[str, DeadlineRow]) -> tuple[
        Optional[date], Optional[str], str, list[dict], list[str], bool]:
    """(start date, anchor kind used, basis, cites, flags, uncertain)."""
    flags: list[str] = []
    if dl.derived_from:
        base = rows.get(dl.derived_from["deadline"])
        if base is None or not base.computed_date:
            return None, None, f"derived from {dl.derived_from['deadline']}, which could not be computed", [], flags, True
        off = int(dl.derived_from.get("offset_days") or 0)
        start = parse_iso_date(base.computed_date) + timedelta(days=off)
        unc = base.status != "computed"
        if unc:
            flags.append(f"Start inherits the uncertainty of {base.deadline_id}.")
        return start, f"end of {base.deadline_id} + {off} day(s)", dl.counts_from, list(base.counted_from_cites), flags, unc
    a = anchors.get(dl.anchor or "")
    if a and a.get("_date"):
        unc = (a.get("certainty") or "document") in UNCERTAIN
        if unc:
            flags.append(f"The {dl.anchor} is {a.get('certainty')}, not read from a document.")
        return a["_date"], dl.anchor, a.get("basis") or dl.counts_from, list(a.get("cites") or []), flags, unc
    if dl.fallback_anchor:
        fb = anchors.get(dl.fallback_anchor)
        if fb and fb.get("_date"):
            flags.append(dl.when_unknown)
            return fb["_date"], dl.fallback_anchor, fb.get("basis") or dl.when_unknown, list(fb.get("cites") or []), flags, True
    return None, None, dl.when_unknown, [], flags, True


def compute_deadlines(playbook: Playbook, anchors: Iterable[dict], today: date) -> list[DeadlineRow]:
    """One row per playbook deadline, in playbook order. Pure: no I/O, no model."""
    idx = index_anchors(anchors)
    rows: dict[str, DeadlineRow] = {}
    out: list[DeadlineRow] = []
    for dl in sorted(playbook.deadlines, key=lambda d: d.order):
        start, kind, basis, cites, flags, uncertain = _start(dl, idx, rows)
        row = DeadlineRow(deadline_id=dl.id, rule=dl.rule, counted_from_kind=kind,
                          counted_from_basis=basis, counted_from_cites=cites, flags=list(flags))
        if start is None:
            row.status = "unknown"
            if dl.when_unknown not in row.flags:
                row.flags.append(dl.when_unknown)
        else:
            end = add_period(start, days=dl.period.days, months=dl.period.months)
            row.counted_from_date = start.isoformat()
            row.computed_date = end.isoformat()
            row.days_left = (end - today).days
            row.status = "computed_uncertain" if uncertain else "computed"
            # compare with the later date the file shows, if any
            chk_kind = dl.check_against
            chk = idx.get(chk_kind or "")
            proxy = False
            if (not chk or not chk.get("_date")) and dl.check_fallback:
                chk = idx.get(dl.check_fallback)
                chk_kind, proxy = dl.check_fallback, bool(chk and chk.get("_date"))
            if chk and chk.get("_date"):
                row.checked_against_kind = chk_kind
                row.checked_against_date = chk["_date"].isoformat()
                row.overrun = chk["_date"] > end
                if proxy:
                    row.flags.append(f"{dl.check_against} is not in the file; {chk_kind} used as the latest "
                                     f"possible date instead.")
                if row.overrun and dl.flags:
                    row.flags.append(dl.flags[0])
        rows[dl.id] = row
        out.append(row)
    return out


__all__ = ["add_period", "compute_deadlines", "index_anchors", "parse_iso_date"]
