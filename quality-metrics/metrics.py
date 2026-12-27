"""Convert one app's metrics.json to Prometheus gauges for VictoriaMetrics."""

import math
import re
from pathlib import PurePosixPath
from statistics import mean
from urllib.parse import quote as urlquote


def validate_repo(repo):
    if not re.fullmatch(r"[A-Za-z0-9-]{1,100}/[A-Za-z0-9._-]{1,100}", repo):
        raise ValueError("Expected owner/repo")
    if repo.split("/")[1] in {".", ".."}:
        raise ValueError("Invalid repository name")


def relative(value):
    path = PurePosixPath(value)
    if (
        path.is_absolute()
        or str(path) != value
        or ".." in path.parts
        or "\\" in value
        or not value.isprintable()
        or len(value) > 512
    ):
        raise ValueError("Expected a repository-relative path")
    return path


def app_path(report):
    # The first reports came from services/<name>, before CI supplied the path.
    path = str(relative(report.get("app_path", "services/" + report["service"])))
    if (
        not re.fullmatch(r"[A-Za-z0-9._/@ ()-]+", path)
        or len(urlquote(path, safe="")) > 240
    ):
        raise ValueError("Invalid application path")
    return path


def validate(report):
    if report.get("schema_version", 1) != 1:
        raise ValueError("Unsupported metrics schema")
    app_path(report)
    if not re.fullmatch(
        r"[A-Za-z0-9._-]{1,70}", report.get("analyzer", "lizard-1.26.2")
    ):
        raise ValueError("Invalid analyzer version")
    rows = report["functions"]
    cov = report["coverage"]
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", report["service"]):
        raise ValueError("Invalid service")
    if not re.fullmatch(r"[0-9a-f]{40}", report["revision"]):
        raise ValueError("Expected a full Git revision")
    if not all(
        re.fullmatch(r"[1-9][0-9]{0,19}", report[k]) for k in ("run_id", "run_attempt")
    ):
        raise ValueError("Missing workflow identity")
    if (
        cov["unit"] not in ("lines", "statements")
        or any(type(cov[k]) is not int for k in ("covered", "total"))
        or not 0 <= cov["covered"] <= cov["total"]
        or not cov["total"]
    ):
        raise ValueError("Invalid coverage")
    if (
        not isinstance(rows, list)
        or not rows
        or any(
            type(row[key]) is not int or not 0 <= row[key] <= 2**31 - 1
            for row in rows
            for key in ("cyclomatic", "cognitive", "code_lines", "line")
        )
    ):
        raise ValueError("Invalid function measurements")
    for row in rows:
        if (
            relative(row["file"]) == PurePosixPath(".")
            or row["line"] < 1
            or row["cyclomatic"] < 1
            or not row["name"]
            or not row["name"].isprintable()
        ):
            raise ValueError("Invalid function location or score")
    for key in ("cyclomatic", "cognitive"):
        if report["max_" + key] != max(row[key] for row in rows):
            raise ValueError(f"Inconsistent {key} peak")
    if report["functions_over_50_code_lines"] != sum(
        r["code_lines"] > 50 for r in rows
    ):
        raise ValueError("Inconsistent long function count")


def scores(report):
    cov = report["coverage"]
    return {
        "coverage_percent": round(100 * cov["covered"] / cov["total"], 2),
        "cyclomatic_max": report["max_cyclomatic"],
        "cognitive_max": report["max_cognitive"],
        "long_functions": report["functions_over_50_code_lines"],
    }


def summary(report):
    rows = report["functions"]
    result = {"functions": len(rows), **scores(report)}
    for key in ("cyclomatic", "cognitive", "code_lines"):
        result[key + "_mean"] = round(mean(r[key] for r in rows), 2)
    return result


def quote(value):
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def prometheus(repo, report, measured_at):
    """Keep full function data in JSON. Export only the five largest cyclomatic scores."""
    validate(report)
    validate_repo(repo)
    if type(measured_at) is not int or measured_at < 1:
        raise ValueError("Expected a Unix timestamp in seconds")
    app = app_path(report)
    rows = report["functions"]
    output = []

    def gauge(name, value, **labels):
        if not math.isfinite(value):
            raise ValueError("Non-finite measurement")
        tags = dict(repo=repo, app=app, **labels)
        attrs = ",".join(f'{k}="{quote(v)}"' for k, v in tags.items())
        output.append(f"code_quality_{name}{{{attrs}}} {value}")

    revision = report["revision"]
    gauge(
        "report_timestamp_seconds",
        measured_at,
        revision=revision,
        run=report["run_id"],
        unit=report["coverage"]["unit"],
        analyzer=""
        if report.get("analyzer", "lizard-1.26.2") == "lizard-1.26.2"
        else report["analyzer"],
    )
    for key, value in summary(report).items():
        gauge(key, value)
    for low, high, band in [
        (1, 5, "1–5"),
        (6, 10, "6–10"),
        (11, 20, "11–20"),
        (21, math.inf, "21+"),
    ]:
        gauge(
            "cyclomatic_functions",
            sum(low <= r["cyclomatic"] <= high for r in rows),
            band=band,
        )
    for n, row in enumerate(sorted(rows, key=lambda r: -r["cyclomatic"])[:5], 1):
        gauge(
            "hotspot",
            row["cyclomatic"],
            revision=revision,
            rank=n,
            function=row["name"][:160],
            file=str(PurePosixPath(app) / row["file"]),
            source=urlquote(str(PurePosixPath(app) / row["file"])),
            line=row["line"],
            cognitive=row["cognitive"],
            code_lines=row["code_lines"],
        )
    return "\n".join(output) + "\n"


def samples(repo, report, measured_at):
    """Use the workflow's start time so a delayed import preserves the timeline."""
    metrics = prometheus(repo, report, measured_at)
    return "".join(f"{line} {measured_at * 1000}\n" for line in metrics.splitlines())
