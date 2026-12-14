"""Typed view of the brief rules (``config/case_rules.py``).

Section order (C1), the state / flag / never matrix (D1), the two fixed phrases
(D3), approval permissions (E1) and the switches from the 9 Dec proposal layer,
confirmed by the advocate on 2026-12-11 (``decided_by`` / ``decided_on`` on each).
The prompt builder and the output filter (``core/case_brief_prompt.py``,
``core/case_brief_filter.py``) read these; the approval routes call
``can_approve`` / ``can_reject``.
"""
from __future__ import annotations

from datetime import date
from functools import lru_cache
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator

from config import case_rules as cfg

Mode = Literal["state", "flag", "never"]
Role = Literal["advocate", "associate"]
Placement = Literal["main", "appendix", "folded"]
SwitchStatus = Literal["pending_advocate_confirmation", "confirmed"]


class BriefSection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(..., pattern=r"^[a-z][a-z0-9_]{1,63}$")
    position: Optional[int] = Field(None, ge=1)
    rank: Optional[int] = Field(None, ge=1, le=3)
    title: str
    placement: Placement
    always_on_top: bool = False
    collapsed: bool = False
    limits: dict[str, Any] = Field(default_factory=dict)
    subsections: list[str] = Field(default_factory=list)
    folded_into: list[str] = Field(default_factory=list)
    holds: str
    trust: Optional[str] = None
    lawyer_answer: str
    status: Literal["confirmed", "provisional"]
    placement_pending_confirmation: bool = False

    @model_validator(mode="after")
    def _shape(self) -> "BriefSection":
        if self.placement == "folded":
            if self.position is not None or not self.folded_into:
                raise ValueError(f"section {self.id}: folded sections have no position and name a target")
        elif self.position is None:
            raise ValueError(f"section {self.id}: needs a position")
        return self


class StatementRule(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(..., pattern=r"^d1_\d{2}$")
    row: int = Field(..., ge=1, le=12)
    situation: str
    example: str
    mode: Mode
    requires: list[str] = Field(default_factory=list)
    lawyer_answer: str
    status: Literal["confirmed", "provisional"]

    @model_validator(mode="after")
    def _never_has_no_requires(self) -> "StatementRule":
        if self.mode == "never" and self.requires:
            raise ValueError(f"{self.id}: a 'never' rule has no rendering conditions")
        return self


class ApprovalRule(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: str
    approve: list[Role] = Field(..., min_length=1)
    approve_if_filing_or_deadline: Optional[list[Role]] = None
    reject: list[Role] = Field(..., min_length=1)
    reject_if_filing_or_deadline: Optional[list[Role]] = None
    lawyer_answer: str
    status: Literal["confirmed", "provisional"]


class Switch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    value: Any
    options: Optional[list[Any]] = None
    stricter: bool
    status: SwitchStatus
    source: str
    description: str
    if_no: str
    decided_by: Optional[str] = None
    decided_on: Optional[date] = None

    @model_validator(mode="after")
    def _value_in_options(self) -> "Switch":
        if self.options is not None and self.value not in self.options:
            raise ValueError(f"value {self.value!r} not among options {self.options!r}")
        return self

    @model_validator(mode="after")
    def _decision_recorded(self) -> "Switch":
        if self.status == "confirmed" and not (self.decided_by and self.decided_on):
            raise ValueError("a confirmed switch records who decided it and when")
        if self.status != "confirmed" and (self.decided_by or self.decided_on):
            raise ValueError("a pending switch has no decision yet")
        return self


class Rules(BaseModel):
    model_config = ConfigDict(extra="forbid")
    provenance: dict[str, str]
    roles: list[str]
    sections: list[BriefSection]
    statement_rules: list[StatementRule]
    phrases: dict[str, str]
    never_say_absent_as: list[str]
    suggestion_kinds: list[str]
    approvals: list[ApprovalRule]
    provisional: dict[str, Switch]

    @model_validator(mode="after")
    def _consistency(self) -> "Rules":
        rows = sorted(r.row for r in self.statement_rules)
        if rows != list(range(1, 13)):
            raise ValueError("D1 has twelve rows, 1..12, each once")
        ids = [r.id for r in self.statement_rules]
        if len(set(ids)) != len(ids):
            raise ValueError("duplicate statement rule ids")
        for r in self.statement_rules:
            for req in r.requires:
                if req.startswith("phrase:") and req.split(":", 1)[1] not in self.phrases:
                    raise ValueError(f"{r.id} requires unknown phrase {req!r}")
        positioned = [s for s in self.sections if s.position is not None]
        pos = sorted(s.position for s in positioned)
        if pos != list(range(1, len(pos) + 1)):
            raise ValueError("section positions must be 1..n without gaps")
        if sum(1 for s in self.sections if s.always_on_top) != 1:
            raise ValueError("exactly one section is always on top")
        top = min(positioned, key=lambda s: s.position)
        if not top.always_on_top:
            raise ValueError("the always-on-top section must be position 1")
        ranks = sorted(s.rank for s in self.sections if s.rank is not None)
        if ranks != [1, 2, 3]:
            raise ValueError("exactly three ranked sections, ranks 1..3")
        sids = {s.id for s in self.sections}
        for s in self.sections:
            for t in s.folded_into:
                if t not in sids:
                    raise ValueError(f"section {s.id} folds into unknown {t!r}")
        kinds = [a.kind for a in self.approvals]
        if sorted(kinds) != sorted(self.suggestion_kinds):
            raise ValueError("approvals must cover every suggestion kind exactly once")
        for a in self.approvals:
            for role in a.approve + a.reject:
                if role not in self.roles:
                    raise ValueError(f"approval {a.kind}: unknown role {role!r}")
        for sid, sw in self.provisional.items():
            if sw.status != "pending_advocate_confirmation" and "confirmed" not in sw.source:
                raise ValueError(f"switch {sid}: confirmed switches must say so in source")
        return self

    # ------------------------------------------------------------ queries
    def section(self, section_id: str) -> BriefSection:
        for s in self.sections:
            if s.id == section_id:
                return s
        raise KeyError(section_id)

    def sections_in_order(self, include_appendix: bool = True) -> list[BriefSection]:
        out = [s for s in self.sections if s.position is not None]
        if not include_appendix:
            out = [s for s in out if s.placement == "main"]
        return sorted(out, key=lambda s: s.position)

    def statement_rule(self, row_or_id: int | str) -> StatementRule:
        for r in self.statement_rules:
            if r.row == row_or_id or r.id == row_or_id:
                return r
        raise KeyError(row_or_id)

    def statement_mode(self, row_or_id: int | str) -> Mode:
        return self.statement_rule(row_or_id).mode

    def approval(self, kind: str) -> ApprovalRule:
        for a in self.approvals:
            if a.kind == kind:
                return a
        raise KeyError(kind)

    def can_approve(self, kind: str, role: str, involves_filing_or_deadline: bool = False) -> bool:
        a = self.approval(kind)
        allowed = a.approve
        if involves_filing_or_deadline and a.approve_if_filing_or_deadline is not None:
            allowed = a.approve_if_filing_or_deadline
        return role in allowed

    def can_reject(self, kind: str, role: str, involves_filing_or_deadline: bool = False) -> bool:
        a = self.approval(kind)
        allowed = a.reject
        if involves_filing_or_deadline and a.reject_if_filing_or_deadline is not None:
            allowed = a.reject_if_filing_or_deadline
        return role in allowed

    def switch(self, switch_id: str) -> Switch:
        return self.provisional[switch_id]

    def provisional_value(self, switch_id: str) -> Any:
        return self.provisional[switch_id].value

    def provisional_enabled(self, switch_id: str) -> bool:
        """Truthiness of a switch; unknown switches are off (never silently on)."""
        sw = self.provisional.get(switch_id)
        return bool(sw.value) if sw is not None else False

    def pending_switches(self) -> list[str]:
        return [k for k, v in self.provisional.items() if v.status == "pending_advocate_confirmation"]

    def confirmed_switches(self) -> list[str]:
        return [k for k, v in self.provisional.items() if v.status == "confirmed"]


@lru_cache(maxsize=None)
def load_rules() -> Rules:
    """The rules, validated once per process."""
    return Rules.model_validate({
        "provenance": cfg.PROVENANCE,
        "roles": cfg.ROLES,
        "sections": cfg.BRIEF_SECTIONS,
        "statement_rules": cfg.STATEMENT_RULES,
        "phrases": cfg.PHRASES,
        "never_say_absent_as": cfg.NEVER_SAY_ABSENT_AS,
        "suggestion_kinds": cfg.SUGGESTION_KINDS,
        "approvals": cfg.APPROVALS,
        "provisional": cfg.PROVISIONAL,
    })


def provisional_enabled(switch_id: str) -> bool:
    return load_rules().provisional_enabled(switch_id)


__all__ = [
    "ApprovalRule", "BriefSection", "Rules", "StatementRule", "Switch",
    "load_rules", "provisional_enabled",
]
