"""Detector output, normalized into one shape the planner and gate share.

Each adapter takes a detector's raw report and returns Findings. Nothing
here runs a detector or reads a file; quality.py does that.
"""

from __future__ import annotations

import fnmatch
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
