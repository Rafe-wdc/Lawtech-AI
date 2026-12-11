"""Playbooks for the case workspace: one per matter type.

A playbook is plain data (what must be proved, what proves it, the deadlines,
the usual defences and the stage map). ``core/case_playbook.py`` validates and
loads it; nothing here is imported by the request path yet (slice 4, review).

Keyed on the ``value`` column of ``config/case_types.MATTER_TYPES``.
"""
from __future__ import annotations

from config.case_playbooks import cheque_dishonour_ni138

PLAYBOOKS: dict[str, dict] = {
    cheque_dishonour_ni138.PLAYBOOK["id"]: cheque_dishonour_ni138.PLAYBOOK,
}

__all__ = ["PLAYBOOKS"]
