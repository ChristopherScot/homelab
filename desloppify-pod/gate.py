"""Decide whether the agent's commit becomes a PR.

Nobody reviews until the month's end, so this is the review that happens
on the night: the detector must agree the targeted findings are gone, the
change must not introduce the problems refactors typically introduce, and
the diff must be code rather than commentary.
"""

from __future__ import annotations

import collections
import json
import os
import posixpath
import re
from dataclasses import dataclass, field

from findings import (COMPLEXITY, DEAD_CODE, DUPLICATION, ERROR_HANDLING, IMPORT_CYCLES,
                      STATIC_ANALYSIS, Finding)
from planner import Task

SUPPRESSION_MARKERS = ("fallow-ignore", "biome-ignore", "eslint-disable", "oxlint-disable",
                       "@ts-expect-error", "@ts-ignore", "nolint", "lint:ignore", "lint:file-ignore",
                       "noqa", "type: ignore")
SUPPRESSION = re.compile("|".join(re.escape(m).replace(r"\ ", r"\s*")
                                  for m in SUPPRESSION_MARKERS))
COMMENT = re.compile(r"^\s*(//|/\*|\*|#)")
MAX_COMMENT_SHARE = 0.25
COMMENT_SHARE_MIN_LINES = 8
LINT_STEPS = ("lint:typecheck", "lint:oxlint", "lint:biome")
GO_CHECKS = (("go", "build", "./..."), ("go", "vet", "./..."))
GO_BUILD_CONSTRAINT = re.compile(r"^//go:build |^//go:linkname |^//export ", re.M)
GO_PLATFORM_FILE = re.compile(
    r"_(aix|android|darwin|dragonfly|freebsd|illumos|ios|js|linux|netbsd|openbsd|plan9|solaris|"
    r"wasip1|windows|386|amd64|arm|arm64|loong64|mips|mips64|mips64le|mipsle|ppc64|ppc64le|"
    r"riscv64|s390x|wasm)(_test)?\.go$")
# Findings any change must not add to the files it touches, whatever its task.
NEVER_INTRODUCE = (STATIC_ANALYSIS, ERROR_HANDLING)
GOLANGCI_CONFIG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "golangci.toml")


GO_DIAGNOSTIC = re.compile(r"^(?P<file>[^\s:]+\.go):\d+(?::\d+)?: (?P<message>.+)$")


def go_diagnostics(output: str) -> collections.Counter:
    """`file: message` for each compiler or vet diagnostic, without positions an edit can shift."""
    found: collections.Counter = collections.Counter()
    for line in output.splitlines():
        match = GO_DIAGNOSTIC.match(line.strip().removeprefix("vet: "))
        if match:
            found[f"{match['file']}: {match['message']}"] += 1
    return found


def new_go_diagnostics(after: str, before: str) -> list[str]:
    """Diagnostics the change adds; an unparseable failure counts as new."""
    added = go_diagnostics(after) - go_diagnostics(before)
    if not go_diagnostics(after) and after.strip():
        return [after.strip().splitlines()[-1]]
    return sorted(added.elements())


def describe_resolution(lang: str) -> str:
    if lang == "go":
        return ("detectors re-run: every targeted finding is gone, no new staticcheck or "
                "error-handling finding in the files it touches")
    return ("detectors re-run: every targeted finding is gone, no new import cycle through "
            "an import the change adds")


def describe_rules(project: str, lang: str = "ts") -> list[str]:
    """The gate's rules in words, rendered from the constants that enforce them."""
    markers = ", ".join(f"`{m}`" for m in SUPPRESSION_MARKERS)
    if lang == "go":
        checks = (", ".join(f"`{' '.join(c)}`" for c in GO_CHECKS)
                  + " report nothing they do not already report without the change, changed "
                  "files are gofmt-formatted, and no test in the module "
                  "(`go test -race ./...`) fails because of the change")
    else:
        checks = ("lint passes, run one step at a time: "
                  + ", ".join(f"`yarn {s}`" for s in LINT_STEPS)
                  + ", and no test related to the changed files fails because of the change")
    where = "the repository" if project in ("", ".") else f"`{project}`"
    return [
        "every targeted finding is gone when the detectors re-run",
        *([] if lang == "go" else ["no import it adds closes a new import cycle"]),
        "a duplication or complexity finding is removed, not moved into any file the change touches",
        *(["no new staticcheck or error-handling finding appears in any file the change touches",
           "a removed symbol is not still referenced from a file with a `//go:build` constraint "
           "or a platform suffix, which this build does not compile"] if lang == "go" else []),
        f"no suppression comments are added ({markers})",
        f"comments are at most {int(MAX_COMMENT_SHARE * 100)}% of the added lines "
        f"(checked once {COMMENT_SHARE_MIN_LINES} or more lines are added)",
        f"nothing outside {where} changes, and nothing under `.github/`",
        checks,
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
            if current and current not in stats.files:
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


DENIED_PREFIXES = (".github/",)


def check_diff(diff: str, allowed_prefixes: tuple[str, ...]) -> list[str]:
    stats = parse_diff(diff)
    problems: list[str] = []
    if not stats.added and stats.removed == 0:
        return ["the commit changes nothing"]

    outside = [f for f in stats.files
               if not any(f.startswith(p) for p in allowed_prefixes)
               or any(f.startswith(p) for p in DENIED_PREFIXES)]
    if outside:
        scope = ("the repository" if allowed_prefixes == ("",)
                 else ", ".join(allowed_prefixes))
        problems.append(f"changes files outside {scope} or in {', '.join(DENIED_PREFIXES)}: "
                        + ", ".join(sorted(set(outside))[:5]))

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


IMPORT_LINE = re.compile(r"\bimport\b|\bfrom\b|\brequire\(")


def _module_stem(path: str) -> str:
    name = posixpath.basename(path).split(".")[0]
    return posixpath.basename(posixpath.dirname(path)) if name == "index" else name


def added_imports(diff: DiffStats) -> dict[str, list[str]]:
    imports: dict[str, list[str]] = {}
    for path, text in diff.added:
        if IMPORT_LINE.search(text):
            imports.setdefault(path, []).append(text)
    return imports


def _adds_cycle_edge(cycle: Finding, imports: dict[str, list[str]]) -> bool:
    members = list(cycle.files) or [cycle.path]
    for source in members:
        lines = imports.get(source, [])
        for target in members:
            if target != source and any(
                    re.search(rf"[/'\"]{re.escape(_module_stem(target))}['\"/.]", line)
                    for line in lines):
                return True
    return False


def check_resolution(task: Task, before: list[Finding], after: list[Finding],
                     diff: DiffStats) -> list[str]:
    """A cycle is the change's only if the diff adds an import along it; other findings only in changed files."""
    problems: list[str] = []
    changed = set(diff.files)
    imports = added_imports(diff)
    after_ids = {f.id for f in after}
    before_ids = {f.id for f in before}

    remaining = [f for f in task.findings if f.id in after_ids]
    if remaining:
        problems.append(f"{len(remaining)} of {len(task.findings)} targeted "
                        f"findings are still reported, e.g. {remaining[0].path}: "
                        f"{remaining[0].message}")

    new = [f for f in after if f.id not in before_ids]
    new_cycles = [f for f in new if f.category == IMPORT_CYCLES and _adds_cycle_edge(f, imports)]
    if new_cycles:
        problems.append(f"introduces {len(new_cycles)} import cycle(s) through an import it "
                        f"adds, e.g. through {new_cycles[0].path}")

    introduced = [f for f in new if f.category in NEVER_INTRODUCE and _touches(f, changed)]
    if introduced:
        problems.append(f"introduces {len(introduced)} new {introduced[0].category} finding(s) "
                        f"in files it touches, e.g. {introduced[0].path}: {introduced[0].message}")

    if task.category in (COMPLEXITY, DUPLICATION):
        same = [f for f in new if f.category == task.category and _touches(f, changed)]
        if same:
            problems.append(f"moves the problem rather than fixing it: "
                            f"{len(same)} new {task.category} finding(s), "
                            f"e.g. {same[0].path}: {same[0].message}")
    return problems


UNNAMED_FAILURE = "(vitest failed without naming a test)"
SUITE_FAILED = "(suite failed to run)"
PACKAGE_FAILED = "(package failed)"


def _relative_to(path: str, root: str) -> str:
    if not root:
        return path
    real, base = os.path.realpath(path), os.path.realpath(root)
    return os.path.relpath(real, base) if real.startswith(base + os.sep) else path


@dataclass(frozen=True)
class TestRun:
    ok: bool
    failed: frozenset[str]
    passed: frozenset[str]
    build_output: dict = field(default_factory=dict)

    @property
    def failures(self) -> frozenset[str]:
        if not self.ok and not self.failed:
            return frozenset({UNNAMED_FAILURE})
        return self.failed

    @classmethod
    def from_report(cls, exit_ok: bool, report: dict | None, root: str = "") -> "TestRun":
        if report is None:
            return cls(ok=False, failed=frozenset(), passed=frozenset())
        failed, passed = set(), set()
        for suite in report.get("testResults", []) or []:
            name = _relative_to(suite.get("name", ""), root)
            assertions = suite.get("assertionResults", []) or []
            for a in assertions:
                key = f"{name} > {a.get('fullName') or a.get('title')}"
                if a.get("status") == "failed":
                    failed.add(key)
                elif a.get("status") == "passed":
                    passed.add(key)
            if suite.get("status") == "failed" and not any(
                    a.get("status") == "failed" for a in assertions):
                failed.add(f"{name} > {SUITE_FAILED}")
        return cls(ok=exit_ok, failed=frozenset(failed), passed=frozenset(passed))

    @classmethod
    def from_go_test(cls, exit_ok: bool, output: str) -> "TestRun":
        failed, passed, any_event = set(), set(), False
        build: dict[str, str] = {}
        for line in output.splitlines():
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(event, dict) and event.get("Action") == "build-output":
                package = event.get("ImportPath", "").split(" ")[0]
                build[package] = build.get(package, "") + event.get("Output", "")
                continue
            if not isinstance(event, dict) or event.get("Action") not in ("pass", "fail"):
                continue
            any_event = True
            package, test = event.get("Package", ""), event.get("Test")
            key = f"{package} > {test}" if test else f"{package} > {PACKAGE_FAILED}"
            if event["Action"] == "fail":
                if test or not any(f.startswith(package + " > ") for f in failed):
                    failed.add(key)
            elif test:
                passed.add(key)
        if not any_event:
            return cls(ok=False, failed=frozenset(), passed=frozenset(), build_output=build)
        return cls(ok=exit_ok, failed=frozenset(failed), passed=frozenset(passed), build_output=build)


@dataclass(frozen=True)
class TestVerdict:
    blamed: frozenset[str]
    excused: frozenset[str]
    unknown: frozenset[str]
    preexisting: frozenset[str] = frozenset()

    @property
    def refuses(self) -> bool:
        return bool(self.blamed)

    @property
    def already_broken(self) -> bool:
        return (not self.blamed and not self.unknown and bool(self.excused)
                and self.excused == self.preexisting)

    def describe_already_broken(self) -> str:
        return (f"{len(self.excused)} related test(s) also fail at the base under the same name, "
                f"so they give no evidence about this change, e.g. {sorted(self.excused)[0]}")

    def describe(self) -> str:
        if self.blamed:
            return (f"{len(self.blamed)} related test(s) fail with the change on every run and "
                    f"pass without it, e.g. {sorted(self.blamed)[0]}")
        parts = []
        if self.excused:
            parts.append(f"{len(self.excused)} also fail without the change")
        if self.unknown:
            parts.append(f"{len(self.unknown)} could not be confirmed either way "
                         f"(flaky, or not runnable without the change)")
        return "related tests fail, but not provably because of the change: " + "; ".join(parts)


def failing_test_files(failures: frozenset[str]) -> list[str]:
    return sorted({f.split(" > ", 1)[0] for f in failures if f != UNNAMED_FAILURE})


def _same_build_failure(test: str, with_change: list[TestRun], without_change: TestRun) -> bool:
    """A package that fails to build with exactly the diagnostics it fails with without the change."""
    if not test.endswith(" > " + PACKAGE_FAILED):
        return False
    package = test.split(" > ", 1)[0]
    before = without_change.build_output.get(package, "")
    afters = [run.build_output.get(package, "") for run in with_change]
    return bool(go_diagnostics(before)) and all(
        go_diagnostics(after) and not new_go_diagnostics(after, before) for after in afters)


def judge_tests(with_change: list[TestRun], without_change: TestRun | None) -> TestVerdict:
    """Blame a test only if it failed on every run with the change and passed in the base run."""
    consistent = frozenset.intersection(*(r.failures for r in with_change)) if with_change else frozenset()
    flaky = frozenset.union(*(r.failures for r in with_change)) - consistent if with_change else frozenset()
    if without_change is None:
        return TestVerdict(blamed=frozenset(), excused=frozenset(), unknown=consistent | flaky)
    blamed, excused, unknown, preexisting = set(), set(), set(flaky), set()
    for test in consistent:
        if test == UNNAMED_FAILURE:
            (blamed if without_change.ok else excused).add(test)
        elif test in without_change.passed:
            blamed.add(test)
        elif test in without_change.failures:
            excused.add(test)
            if not test.endswith((" > " + SUITE_FAILED, " > " + PACKAGE_FAILED)) \
                    or _same_build_failure(test, with_change, without_change):
                preexisting.add(test)
        elif any(
                f.startswith(test.split(" > ", 1)[0] + " > ") for f in without_change.failures):
            excused.add(test)
        else:
            unknown.add(test)
    return TestVerdict(blamed=frozenset(blamed), excused=frozenset(excused), unknown=frozenset(unknown),
                       preexisting=frozenset(preexisting))
