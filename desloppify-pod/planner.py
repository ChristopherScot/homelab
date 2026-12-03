"""Choose tonight's one task from the findings the ledger has not seen.

Categories rotate least-recently-attempted first, so no single detector fills
the month. Within a category the batch is one coherent change: a
directory's dead exports, one cycle, one duplicated block, one function.

Code that main added or changed in the last FRESH_DAYS is often groundwork
for something not wired up yet, so it is not offered as dead code until it
has sat unused for that long.
"""

from __future__ import annotations

import posixpath
from collections import defaultdict
from dataclasses import dataclass

from findings import (
    COMPLEXITY,
    DEAD_CODE,
    DEAD_EXPORTS,
    DEAD_FILES,
    ERROR_HANDLING,
    MODERNIZE,
    DUPLICATION,
    IMPORT_CYCLES,
    STATIC_ANALYSIS,
    WORKFLOW_HARDENING,
    Finding,
)
from ledger import Ledger

PRIORITY = (ERROR_HANDLING, DEAD_EXPORTS, DEAD_CODE, IMPORT_CYCLES, DEAD_FILES, STATIC_ANALYSIS,
            MODERNIZE, DUPLICATION, COMPLEXITY, WORKFLOW_HARDENING)

FRESH_DAYS = 14
UNUSED_UNTIL_SETTLED = (DEAD_EXPORTS, DEAD_FILES, DEAD_CODE)

BATCH_LIMIT = {
    DEAD_EXPORTS: 30,
    DEAD_FILES: 10,
    DEAD_CODE: 15,
    STATIC_ANALYSIS: 20,
    ERROR_HANDLING: 10,
    MODERNIZE: 20,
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
    if category in (DEAD_EXPORTS, DEAD_FILES, DEAD_CODE, STATIC_ANALYSIS, ERROR_HANDLING, MODERNIZE):
        return _by_directory(findings, BATCH_LIMIT[category])
    if category == WORKFLOW_HARDENING:
        return _by_rule(findings, BATCH_LIMIT[category])
    return _heaviest(findings)


def settling(findings: list[Finding], fresh: frozenset[str]) -> list[Finding]:
    """Unused-code findings in files main touched within FRESH_DAYS: possibly groundwork, so left alone."""
    return [f for f in findings if f.category in UNUSED_UNTIL_SETTLED and f.path in fresh]


def plan(findings: list[Finding], ledger: Ledger, enabled: tuple[str, ...],
         tried_in: str | None = None, held: frozenset[str] = frozenset()) -> Task | None:
    """`held` is finding ids not to offer tonight, such as settling()'s."""
    skip = ledger.excluded() | (ledger.tried_in(tried_in) if tried_in else set()) | held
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
