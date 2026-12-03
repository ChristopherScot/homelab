"""What has already been tried, so a run does not repeat it.

The stack lets each run see the code as if earlier fixes were merged, but
a finding an open PR already addresses can still be detected again from
the trunk; the ledger is what keeps it from being planned twice.

Claims are keyed by branch and written before the PR is submitted, then
reconciled against GitHub by branch name on every run, so a run killed
between submitting and recording leaves nothing orphaned.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

CLAIMED = "claimed"
REJECTED = "rejected"
MERGED = "merged"
FAILED = "failed"

MAX_FAILED_ATTEMPTS = 2
MAX_INTERRUPTS = 3
MAX_UNPROVEN = 4
UNPUBLISHED_CLAIM_DAYS = 3
REJECTED_LABEL = "quality-rejected"


@dataclass
class PullRequest:
    state: str
    labels: tuple[str, ...] = ()

    @property
    def rejected(self) -> bool:
        return self.state == "CLOSED" or REJECTED_LABEL in self.labels


@dataclass
class Ledger:
    findings: dict[str, dict] = field(default_factory=dict)
    history: list[dict] = field(default_factory=list)

    @classmethod
    def load(cls, path: Path) -> "Ledger":
        if not path.exists():
            return cls()
        data = json.loads(path.read_text())
        return cls(findings=data.get("findings", {}), history=data.get("history", []))

    def save(self, path: Path) -> None:
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(
            {"findings": self.findings, "history": self.history}, indent=2))
        tmp.replace(path)

    def excluded(self) -> set[str]:
        return {
            fid for fid, entry in self.findings.items()
            if entry["status"] in (CLAIMED, REJECTED, MERGED)
            or (entry["status"] == FAILED
                and entry.get("attempts", 0) >= MAX_FAILED_ATTEMPTS)
            or entry.get("interrupts", 0) >= MAX_INTERRUPTS
            or entry.get("unproven", 0) >= MAX_UNPROVEN
        }

    def mark_tried(self, ids: list[str], night: str) -> None:
        for fid in ids:
            self.findings.setdefault(fid, {"status": "open"})["tried_in"] = night

    def tried_in(self, night: str) -> set[str]:
        return {fid for fid, entry in self.findings.items() if entry.get("tried_in") == night}

    def parked(self, ids: list[str]) -> list[str]:
        return [fid for fid in ids
                if self.findings.get(fid, {}).get("interrupts", 0) >= MAX_INTERRUPTS]

    def claim(self, ids: list[str], *, branch: str, category: str, date: str) -> None:
        for fid in ids:
            self.findings[fid] = {"status": CLAIMED, "branch": branch, "at": date}
        self.history.append({"date": date, "category": category, "branch": branch,
                             "outcome": "submitted", "findings": len(ids)})

    def fail(self, ids: list[str], *, branch: str, category: str,
             date: str, reason: str) -> None:
        """The change itself was judged and refused: costs each finding an attempt."""
        for fid in ids:
            prior = self.findings.get(fid, {})
            attempts = prior.get("attempts", 0) + 1 if prior.get("status") == FAILED else 1
            self.findings[fid] = {"status": FAILED, "branch": branch,
                                  "attempts": attempts, "reason": reason, "at": date}
        self.history.append({"date": date, "category": category, "branch": branch,
                             "outcome": "gate_failed", "reason": reason,
                             "findings": len(ids)})

    def interrupt(self, ids: list[str], *, branch: str, category: str, date: str,
                  reason: str) -> None:
        """The night never reached a verdict on the change: costs no attempt, but is counted."""
        for fid in ids:
            entry = self.findings.setdefault(fid, {"status": "open"})
            entry["interrupts"] = entry.get("interrupts", 0) + 1
            entry["last_interrupt"] = reason
        self.history.append({"date": date, "category": category, "branch": branch,
                             "outcome": "interrupted", "reason": reason})

    def unproven(self, ids: list[str], *, branch: str, category: str, date: str,
                 reason: str) -> None:
        """The change passed its checks but the agent did not prove its claims: costs no attempt,
        but is counted, so a finding the agent keeps failing to prove is eventually left alone."""
        for fid in ids:
            entry = self.findings.setdefault(fid, {"status": "open"})
            entry["unproven"] = entry.get("unproven", 0) + 1
            entry["last_unproven"] = reason
        self.history.append({"date": date, "category": category, "branch": branch,
                             "outcome": "unproven", "reason": reason, "findings": len(ids)})

    def reconcile(self, prs_by_branch: dict[str, PullRequest], today: str) -> list[str]:
        """Fold GitHub's view of each claimed branch back in. Returns ids rejected now."""
        rejected = []
        released = []
        for fid, entry in self.findings.items():
            if entry["status"] != CLAIMED:
                continue
            pr = prs_by_branch.get(entry["branch"])
            if pr is None:
                age = (date.fromisoformat(today) - date.fromisoformat(entry["at"])).days
                if age >= UNPUBLISHED_CLAIM_DAYS:
                    released.append(fid)
            elif pr.state == "MERGED":
                entry["status"] = MERGED
            elif pr.rejected:
                entry["status"] = REJECTED
                rejected.append(fid)
        for fid in released:
            del self.findings[fid]
        return rejected

    def last_attempted(self, category: str) -> str:
        dates = [h["date"] for h in self.history
                 if h["category"] == category]
        return max(dates) if dates else ""
