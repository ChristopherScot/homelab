"""Decide whether the agent's commit becomes a PR.

Nobody reviews until the month's end, so this is the review that happens
on the night: the detector must agree the targeted findings are gone, the
change must not introduce the problems refactors typically introduce, and
the diff must be code rather than commentary.
"""

from __future__ import annotations

import collections
import difflib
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
GO_BUILD = ("go", "build", "./...")
GO_VET = ("go", "vet", "./...")
GO_CHECKS = (GO_BUILD, GO_VET)
GO_TEST = ("go", "test", "-vet=off", "-race")
VITEST_RELATED = ("related", "--run")
VITEST_CHANGED = ("run", "--changed")


def command(parts: tuple[str, ...]) -> str:
    """A command as the rules, the checks and the agent's prompt all show it."""
    return " ".join(parts)
GO_BUILD_CONSTRAINT = re.compile(r"^//go:build |^//go:linkname |^//export ", re.M)
GO_PLATFORM_FILE = re.compile(
    r"_(aix|android|darwin|dragonfly|freebsd|illumos|ios|js|linux|netbsd|openbsd|plan9|solaris|"
    r"wasip1|windows|386|amd64|arm|arm64|loong64|mips|mips64|mips64le|mipsle|ppc64|ppc64le|"
    r"riscv64|s390x|wasm)(_test)?\.go$")
# Findings any change must not add to the files it touches, whatever its task.
NEVER_INTRODUCE = (STATIC_ANALYSIS, ERROR_HANDLING)
GOLANGCI_CONFIG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "golangci.toml")


GO_DIAGNOSTIC = re.compile(r"^(?P<file>[^\s:]+\.go):(?P<line>\d+)(?::(?P<col>\d+))?: (?P<message>.+)$")
HUNK = re.compile(r"^@@ -(?P<old>\d+)(?:,(?P<old_count>\d+))? \+(?P<new>\d+)(?:,(?P<new_count>\d+))? @@")


@dataclass(frozen=True)
class GoDiagnostic:
    file: str | None
    line: int
    col: int
    message: str

    def show(self) -> str:
        return f"{self.file}: {self.message}" if self.file else self.message


TOOLCHAIN_FAILURE = re.compile(
    r"^go: downloading |dial tcp|i/o timeout|TLS handshake|connection (refused|reset)|no such host|"
    r"GOTOOLCHAIN|^go: download go\d", re.M)


def looks_like_toolchain_failure(output: str) -> bool:
    return bool(TOOLCHAIN_FAILURE.search(output))


def parse_go_diagnostics(output: str) -> list[GoDiagnostic]:
    """Compiler and vet diagnostics, continuation lines folded in; other lines kept as they are."""
    found: list[GoDiagnostic] = []
    for raw in output.splitlines():
        if not raw.strip() or raw.startswith("#"):
            continue
        if raw.startswith(("\t", "    ")) and found:
            last = found[-1]
            found[-1] = GoDiagnostic(last.file, last.line, last.col, f"{last.message} {raw.strip()}")
            continue
        line = raw.strip().removeprefix("vet: ")
        match = GO_DIAGNOSTIC.match(line)
        if match:
            found.append(GoDiagnostic(match["file"].removeprefix("./"), int(match["line"]),
                                      int(match["col"] or 0), match["message"]))
        else:
            found.append(GoDiagnostic(None, 0, 0, line))
    return found


@dataclass(frozen=True)
class Hunk:
    old: int
    old_count: int
    new: int
    new_count: int


def diff_hunks(diff: str, prefix: str = "") -> dict[str, list[Hunk]]:
    """Each changed file's hunks, from a -U0 diff, keyed by path relative to the project."""
    hunks: dict[str, list[Hunk]] = {}
    current, in_header = None, False
    for raw in diff.splitlines():
        if raw.startswith("diff --git "):
            current, in_header = None, True
        elif in_header and raw.startswith("+++ "):
            path = raw[4:].removeprefix("b/")
            current = path[len(prefix):] if prefix and path.startswith(prefix) else path
            hunks.setdefault(current, [])
        elif current and (h := HUNK.match(raw)):
            in_header = False
            hunks[current].append(Hunk(int(h["old"]), int(h["old_count"] or 1),
                                       int(h["new"]), int(h["new_count"] or 1)))
    return hunks


def reformatted_lines(source: str, formatted: str) -> set[int]:
    """1-based lines of `source` that gofmt would rewrite, or next to where it would insert."""
    lines: set[int] = set()
    matcher = difflib.SequenceMatcher(None, source.splitlines(), formatted.splitlines(), autojunk=False)
    for tag, i1, i2, _, _ in matcher.get_opcodes():
        if tag in ("replace", "delete"):
            lines.update(range(i1 + 1, i2 + 1))
        elif tag == "insert":
            lines.update((max(i1, 1), i1 + 1))
    return lines


def formatting_is_the_changes(after: tuple[str, str], before: tuple[str, str] | None,
                               hunks: list[Hunk]) -> bool:
    """Whether gofmt's complaints about a file are the change's. Each side is (source, gofmt's
    output). A new file, or one gofmt accepted before the change, is wholly the change's; for one
    it already rejected, a complaint is the change's unless gofmt made the same one at that line's
    position before (realigning neighbours of an added field is the change's, not inherited)."""
    if before is None:
        return bool(reformatted_lines(*after))
    dirty_before = reformatted_lines(*before)
    if not dirty_before:
        return True
    return any(base_line(hunks, n) is None or base_line(hunks, n) not in dirty_before
               for n in reformatted_lines(*after))


def base_line(hunks: list[Hunk], line: int) -> int | None:
    """Where a line of the changed file was before the change; None if the change added it."""
    shift = 0
    for hunk in sorted(hunks, key=lambda h: h.new):
        last = hunk.new + hunk.new_count - 1 if hunk.new_count else hunk.new
        if hunk.new_count and hunk.new <= line <= last:
            return None
        if line <= last:
            break
        shift += hunk.new_count - hunk.old_count
    return line - shift


LINE_MENTION = re.compile(r"\bline (\d+)\b")


def _message_at_base(message: str, hunks: list[Hunk]) -> str | None:
    """The message with any "line N" it quotes moved to the base; None if N is a line the change wrote."""
    mapped = {int(n): base_line(hunks, int(n)) for n in LINE_MENTION.findall(message)}
    if any(line is None for line in mapped.values()):
        return None
    return LINE_MENTION.sub(lambda m: f"line {mapped[int(m.group(1))]}", message)


def new_go_diagnostics(after: str, before: str, hunks: dict[str, list[Hunk]]) -> list[str]:
    """What the change adds. A diagnostic on a line the change added is new. Any other is
    excused only if the same diagnostic stood at that line's position before the change, so
    an edit above a known diagnostic does not blame the change for it, and a new instance of
    a known message elsewhere is not hidden by it. Anything unrecognised must match a line from
    before exactly, and a "too many errors" cut-off is never excused, since what it hides is
    unknown."""
    known = collections.Counter(parse_go_diagnostics(before))
    added = []
    for d in parse_go_diagnostics(after):
        if "too many errors" in d.message:
            added.append(d.show())
            continue
        origin = d
        if d.file in hunks:
            line = base_line(hunks[d.file], d.line)
            message = _message_at_base(d.message, hunks[d.file])
            if line is None or message is None:
                added.append(d.show())
                continue
            origin = GoDiagnostic(d.file, line, d.col, message)
        if known[origin] > 0:
            known[origin] -= 1
        else:
            added.append(d.show())
    return added


def describe_resolution(lang: str) -> str:
    if lang == "go":
        return ("detectors re-run: every targeted finding is gone, no new staticcheck or "
                "error-handling finding in the files it touches")
    return ("detectors re-run: every targeted finding is gone, no new import cycle through "
            "an import the change adds")


def describe_rules(project: str, lang: str = "ts", checks: tuple[str, ...] = ()) -> list[str]:
    """The gate's rules in words, rendered from the constants that enforce them."""
    markers = ", ".join(f"`{m}`" for m in SUPPRESSION_MARKERS)
    named = (", ".join(f"`{c}`" for c in checks) + " pass, ") if checks else ""
    if lang == "go":
        checks_rule = (named + f"`{command(GO_BUILD)}` passes, `{command(GO_VET)}` reports nothing it does not already "
                  "report without the change and nothing on a line the change wrote, every line "
                  "the change wrote is gofmt-formatted, and no test in the module "
                  f"(`{command(GO_TEST)} ./...`) fails because of the change")
    else:
        tests_rule = "no test related to the changed files fails because of the change"
        checks_rule = named + "and " + tests_rule if checks else tests_rule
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
        checks_rule,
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
        for line in output.splitlines():
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict) or event.get("Action") not in ("pass", "fail", "skip"):
                continue
            any_event = True
            if event["Action"] == "skip":
                continue
            package, test = event.get("Package", ""), event.get("Test")
            key = f"{package} > {test}" if test else f"{package} > {PACKAGE_FAILED}"
            if event["Action"] == "fail":
                if test or not any(f.startswith(package + " > ") for f in failed):
                    failed.add(key)
            elif test:
                passed.add(key)
        if not any_event:
            return cls(ok=False, failed=frozenset(), passed=frozenset())
        return cls(ok=exit_ok, failed=frozenset(failed), passed=frozenset(passed))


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
            if not test.endswith((" > " + SUITE_FAILED, " > " + PACKAGE_FAILED)):
                preexisting.add(test)
        elif any(
                f.startswith(test.split(" > ", 1)[0] + " > ") for f in without_change.failures):
            excused.add(test)
        else:
            unknown.add(test)
    return TestVerdict(blamed=frozenset(blamed), excused=frozenset(excused), unknown=frozenset(unknown),
                       preexisting=frozenset(preexisting))
