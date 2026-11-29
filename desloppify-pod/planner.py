"""Choose tonight's one task from the findings the ledger has not seen.

Categories rotate least-recently-attempted first, so no single detector fills
the month. Within a category the batch is one coherent change: a
directory's dead exports, one cycle, one duplicated block, one function.
"""

from __future__ import annotations

import posixpath
from collections import defaultdict
from dataclasses import dataclass

from findings import (
    COMPLEXITY,
    DEAD_EXPORTS,
    DEAD_FILES,
    DUPLICATION,
    IMPORT_CYCLES,
    WORKFLOW_HARDENING,
    Finding,
)
from ledger import Ledger

PRIORITY = (DEAD_EXPORTS, IMPORT_CYCLES, DEAD_FILES, DUPLICATION, COMPLEXITY,
            WORKFLOW_HARDENING)

BATCH_LIMIT = {
    DEAD_EXPORTS: 30,
    DEAD_FILES: 10,
    WORKFLOW_HARDENING: 40,
}


@dataclass
class Task:
    category: str
    findings: list[Finding]

    @property
    def ids(self) -> list[str]:
        return [f.id for f in self.findings]

    @property
    def files(self) -> list[str]:
        seen: dict[str, None] = {}
        for f in self.findings:
            for path in (f.path, *f.files):
                seen.setdefault(path, None)
        return list(seen)

    def to_dict(self) -> dict:
        return {"category": self.category,
                "findings": [f.to_dict() for f in self.findings],
                "files": self.files}

    @classmethod
    def from_dict(cls, d: dict) -> "Task":
        return cls(category=d["category"],
                   findings=[Finding.from_dict(f) for f in d["findings"]])


def _by_directory(findings: list[Finding], limit: int) -> list[Finding]:
    groups: dict[str, list[Finding]] = defaultdict(list)
    for f in findings:
        groups[posixpath.dirname(f.path)].append(f)
    directory = max(groups, key=lambda d: (len(groups[d]), d))
    return sorted(groups[directory], key=lambda f: (f.path, f.line or 0))[:limit]


def _by_rule(findings: list[Finding], limit: int) -> list[Finding]:
    groups: dict[str, list[Finding]] = defaultdict(list)
    for f in findings:
        groups[f.rule].append(f)
    rule = max(groups, key=lambda r: (len(groups[r]), r))
    return sorted(groups[rule], key=lambda f: (f.path, f.line or 0))[:limit]


def _heaviest(findings: list[Finding]) -> list[Finding]:
    return [max(findings, key=lambda f: (f.weight, f.id))]


def batch(category: str, findings: list[Finding]) -> list[Finding]:
    if category in (DEAD_EXPORTS, DEAD_FILES):
        return _by_directory(findings, BATCH_LIMIT[category])
    if category == WORKFLOW_HARDENING:
        return _by_rule(findings, BATCH_LIMIT[category])
    return _heaviest(findings)


def plan(findings: list[Finding], ledger: Ledger,
         enabled: tuple[str, ...], tried_since: str | None = None) -> Task | None:
    skip = ledger.excluded() | (ledger.tried_since(tried_since) if tried_since else set())
    candidates: dict[str, list[Finding]] = defaultdict(list)
    for f in findings:
        if f.category in enabled and f.id not in skip:
            candidates[f.category].append(f)
    if not candidates:
        return None
    order = {c: i for i, c in enumerate(PRIORITY)}
    category = min(candidates,
                   key=lambda c: (ledger.last_attempted(c), order.get(c, len(order))))
    return Task(category=category, findings=batch(category, candidates[category]))
