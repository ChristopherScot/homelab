"""Detector output, normalized into one shape the planner and gate share.

Each adapter takes a detector's raw report and returns Findings. Nothing
here runs a detector or reads a file; quality.py does that.
"""

from __future__ import annotations

import fnmatch
import re
import hashlib
from dataclasses import asdict, dataclass, field

DEAD_EXPORTS = "dead-exports"
DEAD_FILES = "dead-files"
IMPORT_CYCLES = "import-cycles"
DUPLICATION = "duplication"
COMPLEXITY = "complexity"
WORKFLOW_HARDENING = "workflow-hardening"

SEVERITY_RANK = {"critical": 3, "high": 2, "moderate": 1}


@dataclass(frozen=True)
class Finding:
    id: str
    detector: str
    category: str
    path: str
    line: int | None
    message: str
    weight: float = 0.0
    files: tuple[str, ...] = field(default_factory=tuple)
    rule: str = ""

    def to_dict(self) -> dict:
        d = asdict(self)
        d["files"] = list(self.files)
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "Finding":
        return cls(**{**d, "files": tuple(d.get("files", ()))})


@dataclass(frozen=True)
class Scope:
    project: str
    source_root: str = "src"
    excluded: tuple[str, ...] = ()

    def repo_path(self, project_relative: str) -> str:
        return f"{self.project}/{project_relative}"

    def in_scope(self, project_relative: str) -> bool:
        if not project_relative.startswith(self.source_root + "/"):
            return False
        return not any(fnmatch.fnmatch(project_relative, pat) for pat in self.excluded)


def _is_test(path: str) -> bool:
    return ".test." in path or ".spec." in path or "/__tests__/" in path


def _stable_id(prefix: str, *parts: str) -> str:
    digest = hashlib.sha1("\0".join(parts).encode()).hexdigest()[:16]
    return f"{prefix}:{digest}"


def from_fallow(report: dict, scope: Scope) -> list[Finding]:
    check = report.get("check", {}) or {}
    health = report.get("health", {}) or {}
    dupes = report.get("dupes", {}) or {}
    out: list[Finding] = []

    for key in ("unused_exports", "unused_types"):
        for item in check.get(key, []) or []:
            path = item.get("path", "")
            if not scope.in_scope(path):
                continue
            kind = "type" if key == "unused_types" else "export"
            out.append(Finding(
                id=item["finding_id"],
                detector="fallow",
                category=DEAD_EXPORTS,
                path=scope.repo_path(path),
                line=item.get("line"),
                message=f"unused {kind} `{item.get('export_name')}`"
                        + (" (re-export)" if item.get("is_re_export") else ""),
                rule=key,
            ))

    for item in check.get("unused_files", []) or []:
        path = item.get("path", "")
        if not scope.in_scope(path) or _is_test(path):
            continue
        out.append(Finding(
            id=item["finding_id"],
            detector="fallow",
            category=DEAD_FILES,
            path=scope.repo_path(path),
            line=None,
            message="file is not imported by anything reachable",
            rule="unused_files",
        ))

    for item in check.get("circular_dependencies", []) or []:
        files = [f for f in item.get("files", []) if scope.in_scope(f)]
        if len(files) != len(item.get("files", [])) or not files:
            continue
        out.append(Finding(
            id=item["finding_id"],
            detector="fallow",
            category=IMPORT_CYCLES,
            path=scope.repo_path(files[0]),
            line=item.get("line"),
            message=f"import cycle through {len(files)} files",
            weight=-float(item.get("length", len(files))),
            files=tuple(scope.repo_path(f) for f in files),
            rule="circular_dependencies",
        ))

    for group in dupes.get("clone_groups", []) or []:
        instances = group.get("instances", []) or []
        files = sorted({i.get("file", "") for i in instances})
        if not 2 <= len(instances) <= 6:
            continue
        if not all(scope.in_scope(f) and not _is_test(f) for f in files):
            continue
        first = instances[0]
        out.append(Finding(
            id=group["fingerprint"],
            detector="fallow",
            category=DUPLICATION,
            path=scope.repo_path(first.get("file", "")),
            line=first.get("start_line"),
            message=f"{group.get('line_count')} duplicated lines in "
                    f"{len(instances)} places",
            weight=float(group.get("line_count", 0)) * len(instances),
            files=tuple(scope.repo_path(f) for f in files),
            rule="clone_group",
        ))

    hotspot = {h.get("path"): float(h.get("score", 0))
               for h in health.get("hotspots", []) or []}
    for item in health.get("findings", []) or []:
        path = item.get("path", "")
        if not scope.in_scope(path) or _is_test(path):
            continue
        name = item.get("name", "")
        out.append(Finding(
            id=_stable_id("cx", path, name),
            detector="fallow",
            category=COMPLEXITY,
            path=scope.repo_path(path),
            line=item.get("line"),
            message=f"`{name}`: cognitive {item.get('cognitive')}, "
                    f"cyclomatic {item.get('cyclomatic')}, "
                    f"{item.get('line_count')} lines",
            weight=SEVERITY_RANK.get(item.get("severity", ""), 0) * 100
                   + float(item.get("cognitive", 0))
                   + hotspot.get(path, 0.0) * 10,
            rule=item.get("severity", ""),
        ))

    return out


def _sarif_location(result: dict) -> tuple[str, int | None]:
    loc = (result.get("locations") or [{}])[0].get("physicalLocation", {})
    uri = loc.get("artifactLocation", {}).get("uri", "")
    return uri, loc.get("region", {}).get("startLine")


def corroborate_complexity(findings: list[Finding], qlty_sarif: dict) -> list[Finding]:
    """Raise the weight of complexity findings qlty flags too.

    Two detectors measuring differently and agreeing on a function is the
    ranking signal; qlty's own findings are not planned as tasks.
    """
    flagged: set[tuple[str, int]] = set()
    for run in qlty_sarif.get("runs", []) or []:
        for result in run.get("results", []) or []:
            if result.get("ruleId") not in ("qlty:function-complexity",
                                            "qlty:nested-control-flow"):
                continue
            uri, line = _sarif_location(result)
            if line is not None:
                flagged.add((uri, line))

    def agrees(f: Finding) -> bool:
        return f.line is not None and any(
            uri == f.path and abs(line - f.line) <= 2 for uri, line in flagged)

    return [
        Finding(**{**asdict(f), "files": f.files, "weight": f.weight + 1000})
        if f.category == COMPLEXITY and agrees(f) else f
        for f in findings
    ]


def from_zizmor(sarif: dict) -> list[Finding]:
    out: list[Finding] = []
    for run in sarif.get("runs", []) or []:
        for result in run.get("results", []) or []:
            uri, line = _sarif_location(result)
            rule = result.get("ruleId", "")
            out.append(Finding(
                id=_stable_id("zz", rule, uri, str(line)),
                detector="zizmor",
                category=WORKFLOW_HARDENING,
                path=uri,
                line=line,
                message=(result.get("message") or {}).get("text", rule),
                rule=rule,
            ))
    return out


DEAD_CODE = "dead-code"
STATIC_ANALYSIS = "static-analysis"
ERROR_HANDLING = "error-handling"
MODERNIZE = "modernize"
LINE_REFERENCE = re.compile(r"\(?line \d+\)?")

GO_UNUSED = re.compile(r"^(?:func|type|const|var|field|method) `?(?:\(\*?(\w+)\)\.)?([\w.]+)`? is unused")
GO_COGNITIVE = re.compile(r"cognitive complexity (\d+) of func `([^`]+)`")


def _go_relative(path: str, root: str) -> str:
    if root and path.startswith(root.rstrip("/") + "/"):
        return path[len(root.rstrip("/")) + 1:]
    return path


def _go_importable(path: str, package_name: str) -> bool:
    """Code in an importable package may be reached from other modules, which deadcode cannot see."""
    return package_name != "main" and "/internal/" not in f"/{path}"


def from_golangci(report: dict, root: str = "") -> list[Finding]:
    out: list[Finding] = []
    for issue in report.get("Issues", []) or []:
        pos = issue.get("Pos") or {}
        path = _go_relative(pos.get("Filename", ""), root)
        if not path.endswith(".go") or path.endswith("_test.go"):
            continue
        linter, text, line = issue.get("FromLinter", ""), issue.get("Text", ""), pos.get("Line")
        if linter == "unused":
            match = GO_UNUSED.match(text)
            symbol = (".".join(g for g in match.groups() if g)) if match else text
            out.append(Finding(id=_stable_id("go-dead", path, symbol), detector="golangci:unused",
                               category=DEAD_CODE, path=path, line=line,
                               message=f"`{symbol}` is never used", rule="unused"))
        elif linter == "gocognit":
            match = GO_COGNITIVE.search(text)
            score, func = (int(match.group(1)), match.group(2)) if match else (0, text)
            out.append(Finding(id=_stable_id("go-cx", path, func), detector="golangci:gocognit",
                               category=COMPLEXITY, path=path, line=line,
                               message=f"`{func}`: cognitive complexity {score}",
                               weight=float(score), rule="gocognit"))
        elif linter == "nestif":
            depth = re.search(r"complexity: (\d+)", text)
            score = int(depth.group(1)) if depth else 0
            out.append(Finding(id=_stable_id("go-nest", path, LINE_REFERENCE.sub("", text), str(line)),
                               detector="golangci:nestif", category=COMPLEXITY, path=path,
                               line=line, message=text, weight=float(score) * 4, rule="nestif"))
        elif linter == "dupl":
            other = re.search(r"`([^`:]+\.go):\d+-\d+`", text)
            files = tuple(sorted({path, _go_relative(other.group(1), root) if other else path}))
            out.append(Finding(id=_stable_id("go-dup", *files), detector="golangci:dupl",
                               category=DUPLICATION, path=path, line=line,
                               message=text, weight=float(len(issue.get("SourceLines") or [])),
                               files=files, rule="dupl"))
        elif linter in ("nilerr", "errorlint"):
            out.append(Finding(id=_stable_id("go-err", path, linter, LINE_REFERENCE.sub("", text), str(line)),
                               detector=f"golangci:{linter}", category=ERROR_HANDLING,
                               path=path, line=line, message=text, rule=linter))
        elif linter == "modernize":
            out.append(Finding(id=_stable_id("go-mod", path, LINE_REFERENCE.sub("", text), str(line)),
                               detector="golangci:modernize", category=MODERNIZE, path=path,
                               line=line, message=text, rule=text.split(":", 1)[0].strip()))
        elif linter == "staticcheck":
            check = text.split(":", 1)[0].strip()
            out.append(Finding(id=_stable_id("go-sa", path, text, str(line)), detector="golangci:staticcheck",
                               category=STATIC_ANALYSIS, path=path, line=line,
                               message=text, rule=check))
    return out


def from_deadcode(report: list | None, root: str = "") -> list[Finding]:
    out: list[Finding] = []
    for package in report or []:
        name = package.get("Name", "")
        for func in package.get("Funcs", []) or []:
            if func.get("Generated"):
                continue
            pos = func.get("Position") or {}
            path = _go_relative(pos.get("File", ""), root)
            symbol = func.get("Name", "")
            if path.endswith("_test.go") or _go_importable(path, name):
                continue
            out.append(Finding(id=_stable_id("go-dead", path, symbol), detector="deadcode",
                               category=DEAD_CODE, path=path, line=pos.get("Line"),
                               message=f"`{symbol}` is unreachable from any main or test",
                               rule="deadcode"))
    return out


def merge(findings: list[Finding]) -> list[Finding]:
    """Two detectors reporting the same symbol make one finding."""
    seen: dict[str, Finding] = {}
    for f in findings:
        seen.setdefault(f.id, f)
    return list(seen.values())
