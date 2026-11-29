"""Decide whether the agent's commit becomes a PR.

Nobody reviews until the month's end, so this is the review that happens
on the night: the detector must agree the targeted findings are gone, the
change must not introduce the problems refactors typically introduce, and
the diff must be code rather than commentary.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from findings import COMPLEXITY, DUPLICATION, IMPORT_CYCLES, Finding
from planner import Task

SUPPRESSION_MARKERS = ("fallow-ignore", "biome-ignore", "eslint-disable", "oxlint-disable",
                       "@ts-expect-error", "@ts-ignore", "nolint", "noqa", "type: ignore")
SUPPRESSION = re.compile("|".join(re.escape(m).replace(r"\ ", r"\s*")
                                  for m in SUPPRESSION_MARKERS))
COMMENT = re.compile(r"^\s*(//|/\*|\*|#)")
MAX_COMMENT_SHARE = 0.25
COMMENT_SHARE_MIN_LINES = 8
LINT_STEPS = ("lint:typecheck", "lint:oxlint", "lint:biome")


def describe_rules(project: str) -> list[str]:
    """The gate's rules in words, rendered from the constants that enforce them."""
    markers = ", ".join(f"`{m}`" for m in SUPPRESSION_MARKERS)
    return [
        "every targeted finding is gone when the detectors re-run",
        "no new import cycle runs through a file it changes",
        "a duplication or complexity finding is removed, not moved into another changed file",
        f"no suppression comments are added ({markers})",
        f"comments are at most {int(MAX_COMMENT_SHARE * 100)}% of the added lines "
        f"(checked once {COMMENT_SHARE_MIN_LINES} or more lines are added)",
        f"nothing outside `{project}` changes",
        "lint passes, run one step at a time: "
        + ", ".join(f"`yarn {s}`" for s in LINT_STEPS)
        + ", and no test related to the changed files fails because of the change",
    ]


@dataclass
class DiffStats:
    files: list[str] = field(default_factory=list)
    added: list[tuple[str, str]] = field(default_factory=list)
    removed: int = 0


def parse_diff(diff: str) -> DiffStats:
    stats = DiffStats()
    current = ""
    for line in diff.splitlines():
        if line.startswith("+++ "):
            target = line[4:]
            current = target[2:] if target.startswith("b/") else ""
            if current:
                stats.files.append(current)
        elif line.startswith("--- "):
            continue
        elif line.startswith("diff --git "):
            parts = line.split(" b/", 1)
            if len(parts) == 2 and parts[1] not in stats.files:
                stats.files.append(parts[1])
        elif line.startswith("+") and current:
            stats.added.append((current, line[1:]))
        elif line.startswith("-"):
            stats.removed += 1
    return stats


def check_diff(diff: str, allowed_prefixes: tuple[str, ...]) -> list[str]:
    stats = parse_diff(diff)
    problems: list[str] = []
    if not stats.added and stats.removed == 0:
        return ["the commit changes nothing"]

    outside = [f for f in stats.files
               if not any(f.startswith(p) for p in allowed_prefixes)]
    if outside:
        problems.append(f"changes files outside {', '.join(allowed_prefixes)}: "
                        + ", ".join(sorted(outside)[:5]))

    suppressions = [(path, text.strip()) for path, text in stats.added
                    if SUPPRESSION.search(text)]
    if suppressions:
        path, text = suppressions[0]
        problems.append(f"adds {len(suppressions)} suppression comment(s), "
                        f"e.g. {path}: {text[:80]}")

    code = [text for _, text in stats.added if text.strip()]
    comments = [text for text in code if COMMENT.match(text)]
    if len(code) >= COMMENT_SHARE_MIN_LINES and len(comments) / len(code) > MAX_COMMENT_SHARE:
        problems.append(f"{len(comments)} of {len(code)} added lines are comments")
    return problems


def _touches(finding: Finding, changed: set[str]) -> bool:
    return finding.path in changed or any(f in changed for f in finding.files)


def check_resolution(task: Task, before: list[Finding], after: list[Finding],
                     changed_files: list[str]) -> list[str]:
    """A finding only counts as introduced if it runs through a file the change touched."""
    problems: list[str] = []
    changed = set(changed_files)
    after_ids = {f.id for f in after}
    before_ids = {f.id for f in before}

    remaining = [f for f in task.findings if f.id in after_ids]
    if remaining:
        problems.append(f"{len(remaining)} of {len(task.findings)} targeted "
                        f"findings are still reported, e.g. {remaining[0].path}: "
                        f"{remaining[0].message}")

    new = [f for f in after if f.id not in before_ids and _touches(f, changed)]
    new_cycles = [f for f in new if f.category == IMPORT_CYCLES]
    if new_cycles:
        problems.append(f"introduces {len(new_cycles)} import cycle(s), "
                        f"e.g. through {new_cycles[0].path}")

    if task.category in (COMPLEXITY, DUPLICATION):
        same = [f for f in new if f.category == task.category]
        if same:
            problems.append(f"moves the problem rather than fixing it: "
                            f"{len(same)} new {task.category} finding(s), "
                            f"e.g. {same[0].path}: {same[0].message}")
    return problems


def failed_tests(report: dict) -> set[str]:
    """Failing tests from a vitest JSON report, as 'file > test name'."""
    failed = set()
    for suite in report.get("testResults", []) or []:
        name = suite.get("name", "")
        assertions = suite.get("assertionResults", []) or []
        bad = [a for a in assertions if a.get("status") == "failed"]
        for a in bad:
            failed.add(f"{name} > {a.get('fullName') or a.get('title')}")
        if suite.get("status") == "failed" and not bad:
            failed.add(f"{name} > (suite failed to run)")
    return failed


def blame_test_failures(with_change: list[set[str]], without_change: set[str]) -> set[str]:
    """Tests that fail every time with the change and pass without it."""
    if not with_change:
        return set()
    consistent = set.intersection(*with_change)
    return consistent - without_change
