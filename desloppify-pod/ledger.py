"""What has already been tried, so a run does not repeat it.

The stack lets each run see the code as if earlier fixes were merged, but
a finding an open PR already addresses can still be detected again from
the trunk; the ledger is what keeps it from being planned twice. A PR
closed without merging marks its findings rejected for good.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

CLAIMED = "claimed"
REJECTED = "rejected"
MERGED = "merged"
FAILED = "failed"

MAX_FAILED_ATTEMPTS = 2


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
        }

    def claim(self, ids: list[str], *, branch: str, pr: int | None,
              category: str, date: str) -> None:
        for fid in ids:
            self.findings[fid] = {"status": CLAIMED, "branch": branch,
                                  "pr": pr, "at": date}
        self.history.append({"date": date, "category": category,
                             "branch": branch, "pr": pr, "outcome": "submitted",
                             "findings": len(ids)})

    def fail(self, ids: list[str], *, branch: str, category: str,
             date: str, reason: str) -> None:
        for fid in ids:
            prior = self.findings.get(fid, {})
            attempts = prior.get("attempts", 0) + 1 if prior.get("status") == FAILED else 1
            self.findings[fid] = {"status": FAILED, "branch": branch,
                                  "attempts": attempts, "reason": reason, "at": date}
        self.history.append({"date": date, "category": category,
                             "branch": branch, "pr": None, "outcome": "gate_failed",
                             "reason": reason, "findings": len(ids)})

    def apply_pr_states(self, states: dict[int, str]) -> list[str]:
        """Fold GitHub's view of each claimed PR back in. Returns ids rejected now."""
        rejected = []
        for fid, entry in self.findings.items():
            if entry["status"] != CLAIMED or entry.get("pr") is None:
                continue
            state = states.get(entry["pr"])
            if state == "CLOSED":
                entry["status"] = REJECTED
                rejected.append(fid)
            elif state == "MERGED":
                entry["status"] = MERGED
        return rejected

    def last_used(self, category: str) -> str:
        dates = [h["date"] for h in self.history
                 if h["category"] == category and h["outcome"] == "submitted"]
        return max(dates) if dates else ""
