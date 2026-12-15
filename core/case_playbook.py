"""Typed view of a case playbook (``config/case_playbooks``).

A playbook is the lawyer-owned checklist for one matter type: the elements
that must be proved, the documents that prove each, the deadlines and what
they count from, the usual defences and the stage map. This module validates
the data and answers questions about it; it never decides anything legal.

Slice 4, review stage: nothing on the request path imports this yet.
"""
from __future__ import annotations

import re
from datetime import date
from functools import lru_cache
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator

from config.case_playbooks import PLAYBOOKS
from config.case_types import MATTER_TYPES, STAGES

Status = Literal["confirmed", "draft", "provisional"]
Proof = Literal["documents", "deadline", "document_field", "advocate_review"]
Frequency = Literal["common", "occasional", "rare"]

_STAGE_VALUES = {v for v, _ in STAGES}
_MATTER_VALUES = {v for v, _ in MATTER_TYPES}


class Note(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(..., min_length=1)
    status: Status
    switch: Optional[str] = None

    @model_validator(mode="after")
    def _provisional_has_switch(self) -> "Note":
        if self.status == "provisional" and not self.switch:
            raise ValueError("a provisional note must name its switch")
        return self


class Element(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(..., pattern=r"^[a-z][a-z0-9_]{1,63}$")
    order: int = Field(..., ge=1)
    text: str = Field(..., min_length=1)
    draft_text: Optional[str] = None
    lawyer_answer: Optional[str] = None
    status: Status
    switch: Optional[str] = None
    proof: Proof
    deadline: Optional[str] = None
    field: Optional[str] = None
    law: list[str] = Field(default_factory=list)
    flags: list[Note] = Field(default_factory=list)
    notes: list[Note] = Field(default_factory=list)

    @model_validator(mode="after")
    def _shape(self) -> "Element":
        if self.status == "provisional" and not self.switch:
            raise ValueError(f"element {self.id}: provisional without a switch")
        if self.status == "confirmed" and not self.lawyer_answer:
            raise ValueError(f"element {self.id}: confirmed needs the lawyer's words")
        if self.proof == "deadline" and not self.deadline:
            raise ValueError(f"element {self.id}: proof=deadline needs a deadline id")
        if self.proof == "document_field" and not self.field:
            raise ValueError(f"element {self.id}: proof=document_field needs a field")
        if "does not exist" in self.text.lower():
            raise ValueError(f"element {self.id}: forbidden absence wording")
        return self


class DocumentItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(..., min_length=1)
    status: Literal["confirmed", "draft"]
    often_missing: bool = False


class DocumentGroup(BaseModel):
    model_config = ConfigDict(extra="forbid")
    proves: list[str] = Field(..., min_length=1)
    lawyer_answer: Optional[str] = None
    items: list[DocumentItem] = Field(..., min_length=1)


class PaperSort(BaseModel):
    """How to recognise one sort of paper by the name a brief gives it. The
    wording changes from run to run ("Bank Return Memo", "Original Bank Return
    Memo"); the advocate's approve or reject has to stay with the paper."""
    model_config = ConfigDict(extra="forbid")
    id: str = Field(..., pattern=r"^[a-z][a-z0-9_]{1,63}$")
    pattern: str = Field(..., min_length=1)      # searched in the name, any case
    reference: Optional[str] = None              # a number or date that tells two of the same sort apart

    @model_validator(mode="after")
    def _compiles(self) -> "PaperSort":
        re.compile(self.pattern)
        re.compile(self.reference or "")
        return self


class Period(BaseModel):
    model_config = ConfigDict(extra="forbid")
    days: Optional[int] = Field(None, ge=1)
    months: Optional[int] = Field(None, ge=1)

    @model_validator(mode="after")
    def _one_unit(self) -> "Period":
        if (self.days is None) == (self.months is None):
            raise ValueError("a period is days or months, exactly one")
        return self


class Deadline(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(..., pattern=r"^[a-z][a-z0-9_]{1,63}$")
    order: int = Field(..., ge=1)
    rule: str = Field(..., min_length=1)
    period: Period
    counts_from: str = Field(..., min_length=1)
    lawyer_answer: Optional[str] = None
    when_unknown: str = Field(..., min_length=1)
    service_rules: list[str] = Field(default_factory=list)
    flags: list[str] = Field(default_factory=list)
    # How the engine (core/case_deadlines.py) finds the start date: a named
    # anchor the model extracts with a cite, an optional fallback used with an
    # "uncertain" flag, or a start derived from another deadline's end.
    anchor: Optional[str] = None
    fallback_anchor: Optional[str] = None
    derived_from: Optional[dict] = None          # {"deadline": id, "offset_days": n}
    check_against: Optional[str] = None          # anchor compared with the computed date
    check_fallback: Optional[str] = None         # proxy for check_against when it is unknown
    court_filing: bool = False                   # the last day is a day in court: flag a Sunday
    element: str
    status: Status

    @model_validator(mode="after")
    def _anchor_kinds(self) -> "Deadline":
        from core.case_brief_schema import ANCHOR_KINDS
        for name in ("anchor", "fallback_anchor", "check_against", "check_fallback"):
            v = getattr(self, name)
            if v is not None and v not in ANCHOR_KINDS:
                raise ValueError(f"deadline {self.id}: {name}={v!r} is not a known anchor kind")
        if self.derived_from is not None:
            if set(self.derived_from) - {"deadline", "offset_days"} or "deadline" not in self.derived_from:
                raise ValueError(f"deadline {self.id}: derived_from needs 'deadline' (+ optional offset_days)")
        if self.anchor and self.derived_from:
            raise ValueError(f"deadline {self.id}: either an anchor or derived_from, not both")
        return self


class Defence(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(..., pattern=r"^[a-z][a-z0-9_]{1,63}$")
    text: str = Field(..., min_length=1)
    frequency: Frequency
    group: Optional[str] = None
    status: Status


class Stage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(..., pattern=r"^[a-z][a-z0-9_]{1,63}$")
    order: int = Field(..., ge=1)
    name: str = Field(..., min_length=1)
    stage_hint: Optional[str] = None
    lawyer_answer: Optional[str] = None
    next_actions: list[str] = Field(..., min_length=1)
    status: Status

    @model_validator(mode="after")
    def _hint_known(self) -> "Stage":
        if self.stage_hint and self.stage_hint not in _STAGE_VALUES:
            raise ValueError(f"stage {self.id}: unknown stage_hint {self.stage_hint!r}")
        return self


class Display(BaseModel):
    model_config = ConfigDict(extra="forbid")
    always_show_counted_from_and_computed: bool = True
    deadline_statement_rule: str = "d1_01"
    absent_document_phrase: str = "absent_document"


class Playbook(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    matter_types: list[str] = Field(..., min_length=1)
    title: str
    answers_dated: date
    proposals_dated: Optional[date] = None
    confirmation_due: Optional[date] = None
    confirmed_on: Optional[date] = None
    confirmed_by: Optional[str] = None
    display: Display = Field(default_factory=Display)
    elements: list[Element] = Field(..., min_length=1)
    documents: list[DocumentGroup] = Field(default_factory=list)
    paper_sorts: list[PaperSort] = Field(default_factory=list)      # first match wins
    deadlines: list[Deadline] = Field(default_factory=list)
    defences: list[Defence] = Field(default_factory=list)
    stages: list[Stage] = Field(default_factory=list)

    @model_validator(mode="after")
    def _cross_references(self) -> "Playbook":
        ids = [e.id for e in self.elements]
        if len(set(ids)) != len(ids):
            raise ValueError("duplicate element ids")
        orders = [e.order for e in self.elements]
        if sorted(orders) != list(range(1, len(orders) + 1)):
            raise ValueError("element order must be 1..n without gaps")
        for mt in self.matter_types:
            if mt not in _MATTER_VALUES:
                raise ValueError(f"matter type {mt!r} is not in config/case_types.MATTER_TYPES")
        el = set(ids)
        dl = {d.id for d in self.deadlines}
        if len(dl) != len(self.deadlines):
            raise ValueError("duplicate deadline ids")
        for g in self.documents:
            for p in g.proves:
                if p not in el:
                    raise ValueError(f"documents prove unknown element {p!r}")
        for d in self.deadlines:
            if d.element not in el:
                raise ValueError(f"deadline {d.id} points at unknown element {d.element!r}")
            if d.derived_from and d.derived_from["deadline"] not in dl:
                raise ValueError(f"deadline {d.id} derives from unknown deadline {d.derived_from['deadline']!r}")
        proven_by_docs = {p for g in self.documents for p in g.proves}
        for e in self.elements:
            if e.proof == "deadline":
                if e.deadline not in dl:
                    raise ValueError(f"element {e.id} needs deadline {e.deadline!r}")
                back = next(d for d in self.deadlines if d.id == e.deadline)
                if back.element != e.id:
                    raise ValueError(f"deadline {back.id} and element {e.id} disagree")
            if e.proof in ("documents", "document_field") and e.id not in proven_by_docs:
                raise ValueError(f"element {e.id} has no documents that prove it")
        for coll, name in ((self.defences, "defence"), (self.stages, "stage")):
            sids = [x.id for x in coll]
            if len(set(sids)) != len(sids):
                raise ValueError(f"duplicate {name} ids")
        st_orders = [s.order for s in self.stages]
        if st_orders and sorted(st_orders) != list(range(1, len(st_orders) + 1)):
            raise ValueError("stage order must be 1..n without gaps")
        return self

    # ------------------------------------------------------------ queries
    def element(self, element_id: str) -> Element:
        for e in self.elements:
            if e.id == element_id:
                return e
        raise KeyError(element_id)

    def paper_sort(self, name: str) -> Optional[str]:
        """A name for the paper that does not depend on the wording, or None."""
        for p in self.paper_sorts:
            if re.search(p.pattern, name, re.I):
                refs = sorted(set(re.findall(p.reference, name))) if p.reference else []
                return " ".join([p.id, *refs])
        return None

    def documents_for(self, element_id: str) -> list[DocumentItem]:
        out: list[DocumentItem] = []
        for g in self.documents:
            if element_id in g.proves:
                out.extend(g.items)
        return out

    def deadline(self, deadline_id: str) -> Deadline:
        for d in self.deadlines:
            if d.id == deadline_id:
                return d
        raise KeyError(deadline_id)

    def active_elements(self, switch_on) -> list[Element]:
        """Elements in order, dropping any that names a switch which is off.

        Confirmed rows keep their switch (the advocate's 11 Dec 2026 yes was
        given per switch), so a later "no" still removes the row by config.
        ``switch_on(switch_id) -> bool`` is supplied by the caller (normally
        ``core.case_rules.provisional_enabled``) so this module stays free of
        the rules module.
        """
        out = []
        for e in sorted(self.elements, key=lambda x: x.order):
            if e.switch and not switch_on(e.switch):
                continue
            out.append(e)
        return out

    def provisional_switches(self) -> set[str]:
        s: set[str] = set()
        for e in self.elements:
            if e.switch:
                s.add(e.switch)
            for n in list(e.flags) + list(e.notes):
                if n.switch:
                    s.add(n.switch)
        return s


@lru_cache(maxsize=None)
def all_playbooks() -> dict[str, Playbook]:
    """Every playbook, validated once. Raises on a bad config at first use."""
    out: dict[str, Playbook] = {}
    for key, raw in PLAYBOOKS.items():
        pb = Playbook.model_validate(raw)
        if pb.id != key:
            raise ValueError(f"playbook registered as {key!r} but its id is {pb.id!r}")
        out[key] = pb
    return out


@lru_cache(maxsize=None)
def _by_matter_type() -> dict[str, Playbook]:
    out: dict[str, Playbook] = {}
    for pb in all_playbooks().values():
        for mt in pb.matter_types:
            if mt in out:
                raise ValueError(f"matter type {mt!r} claimed by two playbooks")
            out[mt] = pb
    return out


def load_playbook(matter_type: Optional[str]) -> Optional[Playbook]:
    """The playbook for a case's ``matter_type`` slug, or None (no checklist).

    None is a real answer: the brief then has no missing documents, no evidence
    table and no deadlines, and each of the three says that no checklist exists
    for this type (the advocate's answer A2; ``core/case_brief_filter.py``).
    """
    if not matter_type:
        return None
    return _by_matter_type().get(str(matter_type).strip().lower())


__all__ = [
    "Deadline", "Defence", "DocumentGroup", "DocumentItem", "Element", "Note", "Period",
    "Playbook", "Stage", "all_playbooks", "load_playbook",
]
