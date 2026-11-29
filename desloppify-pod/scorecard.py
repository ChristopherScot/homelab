"""A PR's effect on the codebase, measured by fallow and qlty before and after it.

Both reports already exist for every published PR: the night's detection
before the agent ran, and the gate's re-run after. Nothing is scanned here.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

START = "<!-- quality-scorecard:start -->"
END = "<!-- quality-scorecard:end -->"

QLTY_RULES = {
    "qlty:function-complexity": "complex functions",
    "qlty:file-complexity": "complex files",
    "qlty:nested-control-flow": "deeply nested control flow",
    "qlty:boolean-logic": "complex boolean logic",
    "qlty:similar-code": "similar code blocks",
    "qlty:identical-code": "identical code blocks",
}


@dataclass(frozen=True)
class Metric:
    area: str
    name: str
    lower_is_better: bool = True
    decimals: int = 0


METRICS = (
    Metric("Dead code", "unused exports"),
    Metric("Dead code", "unused types"),
    Metric("Dead code", "unused files"),
    Metric("Structure", "import cycles"),
    Metric("Duplication", "duplicated lines"),
    Metric("Duplication", "% duplicated", decimals=2),
    Metric("Duplication", "clone groups"),
    Metric("Complexity", "functions over threshold"),
    Metric("Complexity", "critical functions"),
    Metric("Complexity", "high-severity functions"),
    Metric("Complexity", "average maintainability", lower_is_better=False, decimals=1),
    *(Metric("Smells (qlty)", label) for label in QLTY_RULES.values()),
)

GO_METRICS = (
    Metric("Dead code", "unused or unreachable code"),
    Metric("Error handling", "error-handling findings"),
    Metric("Complexity", "complex functions (gocognit)"),
    Metric("Complexity", "deeply nested blocks (nestif)"),
    Metric("Complexity", "highest cognitive complexity"),
    Metric("Duplication", "duplicated blocks (dupl)"),
    Metric("Static analysis", "staticcheck findings"),
    Metric("Modernisation", "outdated idioms (modernize)"),
    Metric("Security", "reachable vulnerabilities (govulncheck)"),
    *(Metric("Smells (qlty)", label) for label in QLTY_RULES.values()),
)


def measure(fallow: dict | None, qlty: dict | None) -> dict[str, float]:
    values: dict[str, float | None] = {}
    if fallow:
        summary = (fallow.get("check") or {}).get("summary") or {}
        dupes = (fallow.get("dupes") or {}).get("stats") or {}
        health = (fallow.get("health") or {}).get("summary") or {}
        values.update({
            "unused exports": summary.get("unused_exports"),
            "unused types": summary.get("unused_types"),
            "unused files": summary.get("unused_files"),
            "import cycles": summary.get("circular_dependencies"),
            "duplicated lines": dupes.get("duplicated_lines"),
            "% duplicated": dupes.get("duplication_percentage"),
            "clone groups": dupes.get("clone_groups"),
            "functions over threshold": health.get("functions_above_threshold"),
            "critical functions": health.get("severity_critical_count"),
            "high-severity functions": health.get("severity_high_count"),
            "average maintainability": health.get("average_maintainability"),
        })
    if qlty is not None:
        counts = {label: 0 for label in QLTY_RULES.values()}
        for run in qlty.get("runs", []) or []:
            for result in run.get("results", []) or []:
                label = QLTY_RULES.get(result.get("ruleId", ""))
                if label:
                    counts[label] += 1
        values.update(counts)
    return {k: float(v) for k, v in values.items() if v is not None}


def _govulncheck_reachable(stream: str) -> int | None:
    decoder, text, i, reachable, seen = json.JSONDecoder(), stream, 0, set(), False
    while i < len(text):
        rest = text[i:].lstrip()
        if not rest:
            break
        try:
            obj, n = decoder.raw_decode(rest)
        except json.JSONDecodeError:
            return None
        i = len(text) - len(rest) + n
        seen = True
        finding = obj.get("finding") if isinstance(obj, dict) else None
        if finding and any(frame.get("function") for frame in finding.get("trace", [])):
            reachable.add(finding.get("osv"))
    return len(reachable) if seen else None


def measure_go(golangci: dict | None, deadcode: list | None, govulncheck: str | None,
               qlty: dict | None) -> dict[str, float]:
    import findings as fmod
    values: dict[str, float | None] = {}
    if golangci is not None:
        found = fmod.merge(fmod.from_golangci(golangci)
                           + (fmod.from_deadcode(deadcode) if deadcode is not None else []))
        by_rule: dict[str, int] = {}
        for f in found:
            by_rule[f.rule] = by_rule.get(f.rule, 0) + 1
        cognitive = [f.weight for f in found if f.rule == "gocognit"]
        values.update({
            "unused or unreachable code": sum(1 for f in found if f.category == fmod.DEAD_CODE),
            "error-handling findings": sum(1 for f in found if f.category == fmod.ERROR_HANDLING),
            "complex functions (gocognit)": by_rule.get("gocognit", 0),
            "deeply nested blocks (nestif)": by_rule.get("nestif", 0),
            "highest cognitive complexity": max(cognitive) if cognitive else 0,
            "duplicated blocks (dupl)": by_rule.get("dupl", 0),
            "staticcheck findings": sum(1 for f in found if f.category == fmod.STATIC_ANALYSIS),
            "outdated idioms (modernize)": sum(1 for f in found if f.category == fmod.MODERNIZE),
        })
    if govulncheck is not None:
        values["reachable vulnerabilities (govulncheck)"] = _govulncheck_reachable(govulncheck)
    values.update(measure(None, qlty))
    return {k: float(v) for k, v in values.items() if v is not None}


def load(raw_dir: Path) -> dict[str, float]:
    def read(name: str) -> dict | None:
        path = raw_dir / name
        try:
            return json.loads(path.read_text()) if path.exists() else None
        except json.JSONDecodeError:
            return None
    if (raw_dir / "golangci.json").exists():
        vuln = raw_dir / "govulncheck.json"
        dead = raw_dir / "deadcode.json"
        dead_report = None
        if dead.exists() and dead.read_text().strip():
            try:
                dead_report = json.loads(dead.read_text())
            except json.JSONDecodeError:
                dead_report = None
        return measure_go(read("golangci.json"), dead_report,
                          vuln.read_text() if vuln.exists() else None, read("qlty-smells.sarif"))
    return measure(read("fallow.json"), read("qlty-smells.sarif"))


def _fmt(value: float, decimals: int) -> str:
    return f"{value:,.{decimals}f}"


def _delta(metric: Metric, before: float, after: float) -> str:
    change = after - before
    if round(change, metric.decimals) == 0:
        return "·"
    better = (change < 0) == metric.lower_is_better
    sign = "+" if change > 0 else "−"
    return f"{'✅' if better else '⚠️'} {sign}{_fmt(abs(change), metric.decimals)}"


def render(before: dict[str, float], after: dict[str, float]) -> str:
    rows = []
    metrics = GO_METRICS if "unused or unreachable code" in before else METRICS
    for metric in metrics:
        if metric.name not in before or metric.name not in after:
            continue
        b, a = before[metric.name], after[metric.name]
        rows.append(f"| {metric.area} | {metric.name} | {_fmt(b, metric.decimals)} | "
                    f"{_fmt(a, metric.decimals)} | {_delta(metric, b, a)} |")
    if not rows:
        return ""
    return "\n".join([
        START,
        "### Scorecard",
        "",
        "The whole project, measured by the night's detectors on the stack before this "
        "change and again after it, so every difference is this PR's.",
        "",
        "| Area | Metric | Before | After | Change |",
        "|---|---|---:|---:|---|",
        *rows,
        END,
    ])
