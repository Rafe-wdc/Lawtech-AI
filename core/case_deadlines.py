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

When the papers show two different dates for the start (two dated anchors of
one kind, or a contradiction the brief itself reports), the row is
``computed_uncertain`` and its flag gives the other date, its page and the last
date it would lead to. The code does not choose between them (D1 row 8). When
the advocate has chosen (``contradiction["choice"]`` is ``a`` or ``b``), the row
is counted from the chosen date and its flag names the other one.

Counting: "within N days of X" ends on X + N days; "within N months of X" ends
on the same day-of-month N months on (calendar months, end-of-month clamped).
The first day is excluded by taking X itself as day zero. A derived start
(the complaint window) begins ``offset_days`` after the previous window ends.
"""
from __future__ import annotations

import copy
import hashlib
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterable, Optional

from dateutil.relativedelta import relativedelta

from core.case_brief_schema import ANCHOR_KINDS, DeadlineRow
from core.case_playbook import Deadline, Playbook

UNCERTAIN = ("inferred", "client_word")

INDIA = timezone(timedelta(hours=5, minutes=30))
CHOICES = ("a", "b", "both")


def india_today() -> date:
    """The advocate's calendar day. The servers run on UTC, which is still on
    yesterday until 5:30 in the morning."""
    return datetime.now(INDIA).date()

# What the advocate reads instead of the anchor's internal name.
ANCHOR_LABELS = {
    "cheque_date": "the date on the cheque",
    "presentation_date": "the date the cheque was presented",
    "memo_date": "the date on the bank's return memo",
    "memo_receipt_date": "the date the payee received the return memo",
    "notice_sent_date": "the date the notice was sent",
    "notice_receipt_date": "the date the notice was received or refused",
    "complaint_filed_date": "the date the complaint was filed",
}
_CERTAINTY_LABELS = {"inferred": "worked out from other facts", "client_word": "the client's word only"}

# A contradiction counts against an anchor only when both of its sides speak
# about that event: two unrelated dates in one dispute must not cast doubt on
# a deadline.
_ABOUT = {
    "cheque_date": re.compile(r"\bcheque\b.{0,40}\bdate|\bdate.{0,40}\bcheque\b", re.I | re.S),
    "memo_date": re.compile(r"\bmemo", re.I),
    "memo_receipt_date": re.compile(r"\bmemo", re.I),
    "notice_receipt_date": re.compile(r"\b(deliver|refus|receiv|receipt|served|service|unclaimed|returned)", re.I),
}

_MONTHS = {m: i for i, m in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1)}
_MONTH = r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?"
_RE_ISO = re.compile(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b")
_RE_DMY = re.compile(r"(?<!\d)(\d{1,2})[./-](\d{1,2})[./-](\d{4})\b")
_RE_D_MON_Y = re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?" + _MONTH + r",?\s+(\d{4})\b", re.I)
_RE_MON_D_Y = re.compile(r"\b" + _MONTH + r"\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})\b", re.I)
_RE_MON_Y = re.compile(r"\b" + _MONTH + r",?\s+(\d{4})\b", re.I)


def dates_in(text: str) -> set[date]:
    """Full dates written in ``text``, day first as Indian papers write them."""
    found: set[date] = set()

    def add(y, m, d) -> None:
        try:
            found.add(date(int(y), int(m), int(d)))
        except ValueError:
            pass
    t = text or ""
    for y, m, d in _RE_ISO.findall(t):
        add(y, m, d)
    for d, m, y in _RE_DMY.findall(t):
        add(y, m, d)
    for d, mon, y in _RE_D_MON_Y.findall(t):
        add(y, _MONTHS[mon.lower()], d)
    for mon, d, y in _RE_MON_D_Y.findall(t):
        add(y, _MONTHS[mon.lower()], d)
    return found


def month_only(day: Optional[date], text: str) -> bool:
    """True when ``day`` is the 1st of a month that ``text`` names without any
    day: "August 2024" written down as 2024-08-01."""
    if day is None or day.day != 1 or day in dates_in(text):
        return False
    return any(_MONTHS[mon.lower()] == day.month and int(y) == day.year for mon, y in _RE_MON_Y.findall(text or ""))


def say_date(d: date) -> str:
    return f"{d.day} {d:%b %Y}"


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


def _side(src: dict) -> tuple[str, set[date], set]:
    """(text, dates, document labels) of one side of a contradiction. The
    statement's own dates count; the quote is read only when it has none."""
    cites = src.get("cites") or []
    stmt = src.get("statement") or ""
    quotes = " ".join(c.get("quote") or "" for c in cites)
    return f"{stmt} {quotes}", dates_in(stmt) or dates_in(quotes), {c.get("label") for c in cites if c.get("label")}


def other_dates(anchors: Iterable[dict], contradictions: Iterable[dict] = ()) -> dict[str, dict[date, str]]:
    """Per anchor kind, the other dates the papers show for it, each with its
    page reference ("D3 p.2"). Empty when the papers agree."""
    anchors = list(anchors or [])
    used = index_anchors(anchors)
    out: dict[str, dict[date, str]] = {}

    def note(kind: str, d: date, cites: list[dict]) -> None:
        where = ", ".join(dict.fromkeys(f"{c['label']} p.{c['page']}" for c in cites if c.get("label") and c.get("page")))
        out.setdefault(kind, {}).setdefault(d, where)

    for a in anchors:
        kind, d = a.get("kind"), parse_iso_date(a.get("date"))
        if kind in used and d and d != used[kind]["_date"]:
            note(kind, d, a.get("cites") or [])
    for c in contradictions or []:
        sides = [c.get("source_a") or {}, c.get("source_b") or {}]
        read = [_side(s) for s in sides]
        for kind, about in _ABOUT.items():
            day = (used.get(kind) or {}).get("_date")
            if not day or not all(about.search(text) for text, _, _ in read):
                continue
            labels = {x.get("label") for x in used[kind].get("cites") or [] if x.get("label")}
            elsewhere = {a["_date"] for k, a in used.items() if k != kind and a["_date"]}
            for mine, other in ((0, 1), (1, 0)):
                if day not in read[mine][1] or day in read[other][1]:
                    continue
                if labels and not labels & read[mine][2]:
                    continue
                for d in sorted(read[other][1] - elsewhere):
                    note(kind, d, sides[other].get("cites") or [])
    return out


def conflict_signature(side: dict) -> str:
    """What one side of a contradiction says, independent of its wording: its
    dates and the documents it comes from; its words only when it has no date."""
    _, days, _ = _side(side)
    if not days:
        return re.sub(r"\W+", " ", (side.get("statement") or "").lower()).strip()
    docs = sorted({c.get("doc_id") or "" for c in side.get("cites") or []})
    return "+".join(d.isoformat() for d in sorted(days)) + "@" + ",".join(docs)


def conflict_key(contradiction: dict) -> str:
    """One key for the same conflict in every later brief, so the advocate's
    choice is kept however the next brief words it."""
    sides = sorted(conflict_signature(contradiction.get(k) or {}) for k in ("source_a", "source_b"))
    return hashlib.sha1(("conflict|" + "|".join(sides)).encode("utf-8")).hexdigest()[:16]


def _settle(anchors: Iterable[dict], contradictions: Iterable[dict]) -> tuple[list[dict], list[dict]]:
    """Apply the advocate's choices: ``(anchors, contradictions still open)``.
    A choice moves a start date only when both sides speak about that event and
    the chosen side gives exactly one date for it. Anything else stays open, so
    the row keeps its uncertain flag rather than losing it on a guess."""
    out = [dict(a) for a in anchors or []]
    still_open: list[dict] = []
    for c in contradictions or []:
        if c.get("choice") not in ("a", "b"):
            still_open.append(c)
            continue
        mine, other = (c.get("source_a") or {}, c.get("source_b") or {})
        if c["choice"] == "b":
            mine, other = other, mine
        (tm, dm, _), (to, do, _) = _side(mine), _side(other)
        applied = False
        for kind, about in _ABOUT.items():
            used = {parse_iso_date(a.get("date")) for a in out if a.get("kind") == kind} - {None}
            if not used or not (about.search(tm) and about.search(to)):
                continue
            elsewhere = {parse_iso_date(a.get("date")) for a in out if a.get("kind") != kind} - {None}
            pick, drop = sorted(dm - do - elsewhere), sorted(do - dm)
            if len(pick) != 1 or not used & ({pick[0]} | set(drop)):
                continue
            where = ", ".join(dict.fromkeys(f"{x['label']} p.{x['page']}" for x in other.get("cites") or []
                                            if x.get("label") and x.get("page")))
            said = " and ".join(say_date(d) for d in drop)
            out = [a for a in out if a.get("kind") != kind or parse_iso_date(a.get("date")) not in {pick[0], *drop}]
            out.insert(0, {"kind": kind, "date": pick[0].isoformat(), "certainty": "document",
                           "basis": "the date the advocate chose", "cites": list(mine.get("cites") or []),
                           "chosen_note": f"Counted from {say_date(pick[0])}, the date you chose"
                                          + (f". The papers also show {said}{f' ({where})' if where else ''}."
                                             if said else ".")})
            applied = True
        if not applied:
            still_open.append(c)
    return out, still_open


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
            flags.append(f"The start date is uncertain because the step before it is: {base.rule}.")
        return start, f"end of {base.deadline_id} + {off} day(s)", dl.counts_from, list(base.counted_from_cites), flags, unc
    a = anchors.get(dl.anchor or "")
    if a and a.get("_date"):
        if a.get("chosen_note"):
            flags.append(a["chosen_note"])
        unc = (a.get("certainty") or "document") in UNCERTAIN
        if unc:
            flags.append(f"The start date is uncertain: {ANCHOR_LABELS[dl.anchor]} is "
                         f"{_CERTAINTY_LABELS[a['certainty']]}, not read from a document.")
        return a["_date"], dl.anchor, a.get("basis") or dl.counts_from, list(a.get("cites") or []), flags, unc
    if dl.fallback_anchor:
        fb = anchors.get(dl.fallback_anchor)
        if fb and fb.get("_date"):
            flags.append(f"The start date is uncertain: the papers do not show {ANCHOR_LABELS[dl.anchor]}, so "
                         f"{ANCHOR_LABELS[dl.fallback_anchor]} is used.")
            return fb["_date"], dl.fallback_anchor, fb.get("basis") or dl.when_unknown, list(fb.get("cites") or []), flags, True
    return None, None, dl.when_unknown, [], flags, True


def compute_deadlines(playbook: Playbook, anchors: Iterable[dict], today: date,
                      contradictions: Iterable[dict] = ()) -> list[DeadlineRow]:
    """One row per playbook deadline, in playbook order. Pure: no I/O, no model.
    ``contradictions`` are the brief's own, with resolved cites and, once the
    advocate has decided, a ``choice``."""
    anchors, contradictions = _settle(anchors, contradictions)
    idx = index_anchors(anchors)
    others = other_dates(anchors, contradictions)
    other_ends: dict[str, list[date]] = {}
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
            ends = other_ends[dl.id] = []
            if dl.derived_from:
                off = timedelta(days=int(dl.derived_from.get("offset_days") or 0))
                for base_end in other_ends.get(dl.derived_from["deadline"], []):
                    ends.append(add_period(base_end + off, days=dl.period.days, months=dl.period.months))
                    row.flags.append(f"If that step ended on {say_date(base_end)}, the last date here would be "
                                     f"{say_date(ends[-1])}.")
            else:
                for d, where in others.get(kind or "", {}).items():
                    ends.append(add_period(d, days=dl.period.days, months=dl.period.months))
                    row.flags.append(f"The papers also show {say_date(d)} for {ANCHOR_LABELS[kind]}"
                                     f"{f' ({where})' if where else ''}. Counted from {say_date(d)}, the last date "
                                     f"would be {say_date(ends[-1])}.")
            uncertain = uncertain or bool(ends)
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
                    row.flags.append(f"The papers do not show {ANCHOR_LABELS[dl.check_against]}; "
                                     f"{ANCHOR_LABELS[chk_kind]} is used as the latest possible date instead.")
                if row.overrun and dl.flags:
                    row.flags.append(dl.flags[0])
            row.still_open = bool(dl.check_against) and row.checked_against_date is None
            if dl.court_filing and end.weekday() == 6 and row.overrun is not False:
                row.flags.append(f"{say_date(end)} is a Sunday. The system does not check court holidays: "
                                 f"confirm the last working day for filing.")
        rows[dl.id] = row
        out.append(row)
    return out


def next_open_deadline(rows: Iterable[dict]) -> Optional[dict]:
    """The earliest last date that the papers do not show as done, for the case
    list. It may already be past: that is the one the advocate most needs to see."""
    live = [r for r in rows or [] if r.get("still_open") and parse_iso_date(r.get("computed_date"))]
    if not live:
        return None
    r = min(live, key=lambda x: x["computed_date"])
    return {"deadline_id": r["deadline_id"], "rule": r["rule"], "date": r["computed_date"],
            "uncertain": r.get("status") != "computed"}


def _section(brief: dict, sid: str) -> dict:
    return next((s.get("content") or {} for s in brief.get("sections") or [] if isinstance(s, dict)
                 and s.get("id") == sid), {})


def apply_choices(brief: dict, choices: dict[str, str], playbook: Optional[Playbook], today: date) -> dict:
    """The brief with the advocate's choices on its conflicts, and its deadlines
    counted again from them. ``choices`` maps a conflict key to ``a``, ``b`` or
    ``both``; a key that is absent is undecided. A new dict; no model is asked."""
    out = copy.deepcopy(brief or {})
    conflicts = _section(out, "facts").get("contradictions") or []
    for c in conflicts:
        c["choice"] = choices.get(c.get("suggestion_key") or "")
    if playbook is not None and conflicts:
        rows = [r.model_dump() for r in compute_deadlines(playbook, out.get("anchors") or [], today, conflicts)]
        out["deadlines"] = rows
        if "rows" in _section(out, "deadlines"):
            _section(out, "deadlines")["rows"] = copy.deepcopy(rows)
    return out


def refresh_days_left(brief: Optional[dict], today: date) -> Optional[dict]:
    """``days_left`` as of ``today``. The stored number is from the day the brief
    was written and would be wrong every day after it."""
    if not brief:
        return brief
    out = copy.deepcopy(brief)
    for rows in (out.get("deadlines") or [], _section(out, "deadlines").get("rows") or []):
        for r in rows:
            end = parse_iso_date(r.get("computed_date"))
            r["days_left"] = (end - today).days if end else None
    return out


__all__ = ["ANCHOR_LABELS", "CHOICES", "add_period", "apply_choices", "compute_deadlines", "conflict_key",
           "conflict_signature", "dates_in", "index_anchors", "india_today", "month_only", "next_open_deadline",
           "other_dates", "parse_iso_date", "refresh_days_left", "say_date"]
