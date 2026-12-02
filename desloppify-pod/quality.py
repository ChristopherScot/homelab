"""The quality work source: detect, refresh, plan, gate, record, pr-body.

nightly-desloppify.sh calls one subcommand per step when
DESLOP_SOURCE=quality, passing the project, branch prefix and trunk it
owns. Each step reads and writes JSON on the PVC, so a step can be rerun
by hand against the files a night left behind.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

import evidence  # noqa: E402
import gate  # noqa: E402
import repo_profile  # noqa: E402
import scorecard  # noqa: E402
from findings import (  # noqa: E402
    COMPLEXITY,
    DEAD_CODE,
    DEAD_EXPORTS,
    DEAD_FILES,
    DUPLICATION,
    ERROR_HANDLING,
    IMPORT_CYCLES,
    MODERNIZE,
    STATIC_ANALYSIS,
    WORKFLOW_HARDENING,
    Finding,
    Scope,
    corroborate_complexity,
    from_deadcode,
    from_fallow,
    from_golangci,
    from_zizmor,
    merge,
)
import ledger as ledger_mod  # noqa: E402
from ledger import Ledger, PullRequest  # noqa: E402
from planner import Task, plan  # noqa: E402

HERE = Path(__file__).parent
EXCLUDED = ("*/generated/*", "*.generated.*")
ENABLED_BY_LANG = {
    "ts": (DEAD_EXPORTS, IMPORT_CYCLES, DEAD_FILES, DUPLICATION, COMPLEXITY),
    "go": (ERROR_HANDLING, DEAD_CODE, STATIC_ANALYSIS, MODERNIZE, DUPLICATION, COMPLEXITY),
}
ENABLED = ENABLED_BY_LANG["ts"]
NOTHING_TO_PLAN = 3


class InfraError(RuntimeError):
    """The night could not reach a verdict on the change."""


def _scope(project: str) -> Scope:
    return Scope(project=project, excluded=EXCLUDED + repo_profile.load().exclude)


def _shell(command: str, repo: Path, timeout: int = 1800) -> subprocess.CompletedProcess:
    """A profile command, run with bash from the repository root."""
    return _run(["bash", "-c", command], cwd=repo, timeout=timeout)


def _profile_checks(repo: Path, profile: repo_profile.Profile) -> tuple[list[str], list[str]]:
    """(problems, checks that ran) for the profile's checks, run in order from the repo root."""
    for command in profile.checks:
        step = _shell(command, repo, timeout=2400)
        if step.returncode != 0:
            return [f"`{command}` fails: {_tail(step)}"], []
    return [], ([", ".join(f"`{c}`" for c in profile.checks) + " pass"] if profile.checks else [])


def _profile_setup(repo: Path, profile: repo_profile.Profile) -> None:
    """Check the environment, then prepare for the tests, from the project directory.
    A failure in either means no verdict can be reached."""
    where = repo / profile.project_dir
    for command in profile.preflight:
        step = _shell(command, where, timeout=300)
        if step.returncode != 0:
            raise InfraError(f"preflight `{command}` failed: {_tail(step, 4)}")
    for command in profile.setup:
        step = _shell(command, where, timeout=1200)
        if step.returncode != 0:
            raise InfraError(f"test setup `{command}` failed: {_tail(step, 4)}")


def cmd_profile(args) -> int:
    sys.stdout.write(repo_profile.shell_exports(repo_profile.load()))
    return 0


def _exclude_evidence(repo: Path, profile: repo_profile.Profile) -> None:
    config = evidence.EvidenceConfig.from_profile(profile.evidence)
    if not config:
        return
    line = f"/{profile.project_dir + '/' if profile.project_dir else ''}{config.dir}/"
    exclude = repo / ".git" / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    existing = exclude.read_text().splitlines() if exclude.exists() else []
    if line not in existing:
        exclude.write_text("\n".join(existing + [line]) + "\n")


def cmd_evidence_preview(args) -> int:
    """Seed and render the agent's scenarios on the change alone, so it can look before the gate does."""
    repo = Path(args.repo_dir)
    profile = repo_profile.load()
    config = evidence.EvidenceConfig.from_profile(profile.evidence)
    if not config:
        print("this project has no evidence configuration")
        return 1
    project_dir = repo / profile.project_dir
    placed = project_dir / config.dir
    out = Path(args.out)
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir(parents=True)
    seeded = _run(evidence.seed_command(config), cwd=project_dir, timeout=1200)
    if seeded.returncode != 0:
        print(f"the seed failed:\n{_tail(seeded, 20)}")
        return 1
    try:
        users = json.loads((placed / "users.json").read_text())
        scenarios = json.loads((placed / "scenarios.json").read_text())
    except (OSError, ValueError) as exc:
        print(f"cannot read users.json or scenarios.json in {placed}: {exc}")
        return 1
    results = evidence.capture_side(config, project_dir, scenarios, users, out, out / "server.log")
    for item in results:
        if item.get("screenshot"):
            item["screenshot"] = str(out / item["screenshot"])
    print(json.dumps(results, indent=2))
    return 0


def cmd_install(args) -> int:
    repo = Path(args.repo_dir)
    _exclude_evidence(repo, repo_profile.load())
    for command in repo_profile.load().install:
        step = _shell(command, repo, timeout=3600)
        if step.returncode != 0:
            print(f"FATAL: `{command}` failed")
            print(_tail(step, 15))
            return 1
    return 0


def _run(cmd: list[str], cwd: Path, timeout: int = 1800) -> subprocess.CompletedProcess:
    proc = subprocess.Popen(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, start_new_session=True,
                            env={**os.environ, "DO_NOT_TRACK": "1"})
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.communicate()
        raise
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)


def _json_or_none(text: str) -> dict | None:
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None


def _tail(proc: subprocess.CompletedProcess, lines: int = 8) -> str:
    return " | ".join((proc.stdout + proc.stderr).strip().splitlines()[-lines:])


def _exclude_from_git(repo: Path, entry: str) -> None:
    git_path = _run(["git", "rev-parse", "--git-path", "info/exclude"], cwd=repo)
    if git_path.returncode != 0:
        raise InfraError(f"not a git checkout: {repo}")
    exclude = Path(git_path.stdout.strip())
    if not exclude.is_absolute():
        exclude = repo / exclude
    exclude.parent.mkdir(parents=True, exist_ok=True)
    lines = exclude.read_text().splitlines() if exclude.exists() else []
    if entry not in lines:
        exclude.write_text("\n".join([*lines, entry]) + "\n")


def _qlty_smells(repo: Path, target: str, raw_dir: Path) -> tuple[dict | None, str | None]:
    qlty_dir = repo / ".qlty"
    qlty_dir.mkdir(exist_ok=True)
    (qlty_dir / "qlty.toml").write_text((HERE / "qlty.toml").read_text())
    _exclude_from_git(repo, ".qlty/")
    try:
        qlty = _run(["qlty", "smells", "--sarif", "--no-upgrade-check", target], cwd=repo)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, f"qlty smells did not run: {exc}"
    (raw_dir / "qlty-smells.sarif").write_text(qlty.stdout)
    sarif = _json_or_none(qlty.stdout)
    if sarif is None:
        return None, f"qlty smells produced no SARIF (rc={qlty.returncode})"
    return sarif, None


def run_go_detectors(repo: Path, project: str, raw_dir: Path) -> tuple[list[Finding], list[str]]:
    raw_dir.mkdir(parents=True, exist_ok=True)
    root = repo / project
    warnings: list[str] = []
    lint = _run(["golangci-lint", "run", "-c", gate.GOLANGCI_CONFIG,
                 f"--output.json.path={raw_dir / 'golangci.json'}", "--output.text.path=/dev/null",
                 "--issues-exit-code=0", "--show-stats=false", "./..."], cwd=root, timeout=1800)
    report = _json_or_none((raw_dir / "golangci.json").read_text()) \
        if (raw_dir / "golangci.json").exists() else None
    if report is None:
        raise InfraError(f"golangci-lint produced no report (rc={lint.returncode}): {_tail(lint, 6)}")
    findings = from_golangci(report, str(repo))

    dead = _run(["deadcode", "-test", "-json", "./..."], cwd=root, timeout=1800)
    (raw_dir / "deadcode.json").write_text(dead.stdout)
    unreachable = _json_or_none(dead.stdout) if dead.stdout.strip() else []
    if dead.returncode != 0 or unreachable is None:
        warnings.append(f"deadcode did not report (rc={dead.returncode}): {_tail(dead, 3)}")
    else:
        findings += from_deadcode(unreachable, str(repo))

    vuln = _run(["govulncheck", "-format", "json", "./..."], cwd=root, timeout=1200)
    (raw_dir / "govulncheck.json").write_text(vuln.stdout)
    if not vuln.stdout.strip():
        warnings.append(f"govulncheck did not report (rc={vuln.returncode}): {_tail(vuln, 3)}")

    sarif, warning = _qlty_smells(repo, project, raw_dir)
    if warning:
        warnings.append(warning)
    return merge(findings), warnings


def run_detectors(repo: Path, project: str, raw_dir: Path,
                  lang: str = "ts") -> tuple[list[Finding], list[str]]:
    if lang == "go":
        return run_go_detectors(repo, project, raw_dir)
    raw_dir.mkdir(parents=True, exist_ok=True)
    scope = _scope(project)
    warnings: list[str] = []

    try:
        fallow = _run(["fallow", "-c", str(HERE / "fallowrc.json"),
                       "--format", "json", "--quiet"], cwd=repo / project)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise InfraError(f"fallow did not run: {exc}") from exc
    (raw_dir / "fallow.json").write_text(fallow.stdout)
    report = _json_or_none(fallow.stdout)
    if report is None or report.get("error"):
        raise InfraError(f"fallow produced no report (rc={fallow.returncode}): "
                         f"{(fallow.stderr or fallow.stdout)[:400]}")
    findings = from_fallow(report, scope)

    sarif, warning = _qlty_smells(repo, f"{project}/{scope.source_root}", raw_dir)
    if warning:
        warnings.append(warning + "; complexity ranking falls back to fallow alone")
    else:
        findings = corroborate_complexity(findings, sarif)

    if WORKFLOW_HARDENING in ENABLED and (repo / ".github" / "workflows").is_dir():
        zizmor = _run(["zizmor", "--offline", "--format", "sarif", ".github/workflows"],
                      cwd=repo)
        (raw_dir / "zizmor.sarif").write_text(zizmor.stdout)
        zsarif = _json_or_none(zizmor.stdout)
        if zsarif is None:
            warnings.append(f"zizmor produced no SARIF (rc={zizmor.returncode})")
        else:
            findings += from_zizmor(zsarif)

    return findings, warnings


def _write_findings(path: Path, findings: list[Finding], warnings: list[str]) -> None:
    path.write_text(json.dumps({"findings": [f.to_dict() for f in findings],
                                "warnings": warnings}, indent=2))


def _read_findings(path: Path) -> list[Finding]:
    return [Finding.from_dict(f) for f in json.loads(path.read_text())["findings"]]


def cmd_detect(args) -> int:
    try:
        findings, warnings = run_detectors(Path(args.repo_dir), args.project,
                                           Path(args.raw_dir), args.lang)
    except InfraError as exc:
        print(f"quality_detect error={json.dumps(str(exc))}")
        return 1
    _write_findings(Path(args.out), findings, warnings)
    counts: dict[str, int] = {}
    for f in findings:
        counts[f.category] = counts.get(f.category, 0) + 1
    print("quality_detect " + " ".join(f"{k}={v}" for k, v in sorted(counts.items())))
    for w in warnings:
        print(f"quality_detect_warning detail={json.dumps(w)}")
    return 0


def prs_by_branch(listing: list[dict]) -> dict[str, PullRequest]:
    return {
        pr["headRefName"]: PullRequest(
            state=pr["state"],
            labels=tuple(label["name"] for label in pr.get("labels", []) or []))
        for pr in listing
    }


def cmd_refresh(args) -> int:
    out = subprocess.run(
        ["gh", "pr", "list", "--repo", args.repo, "--state", "all", "--limit", "1000",
         "--search", f"head:{args.branch_prefix}",
         "--json", "number,state,headRefName,labels"],
        capture_output=True, text=True)
    if out.returncode != 0:
        print(f"quality_refresh error={json.dumps(out.stderr[:300])}")
        return 1
    prs = prs_by_branch([pr for pr in json.loads(out.stdout)
                         if pr["headRefName"].startswith(args.branch_prefix)])
    ledger_path = Path(args.ledger)
    ledger = Ledger.load(ledger_path)
    rejected = ledger.reconcile(prs, date.today().isoformat())
    ledger.save(ledger_path)
    print(f"quality_refresh prs={len(prs)} newly_rejected={len(rejected)}")
    return 0


def cmd_plan(args) -> int:
    ledger = Ledger.load(Path(args.ledger))
    task = plan(_read_findings(Path(args.findings)), ledger, ENABLED_BY_LANG[args.lang],
                tried_in=args.skip_tried_in)
    if task is None:
        print("quality_plan outcome=nothing_to_do")
        return NOTHING_TO_PLAN
    Path(args.out).write_text(json.dumps(task.to_dict(), indent=2))
    print(f"quality_plan category={task.category} findings={len(task.findings)} "
          f"files={len(task.files)}")
    return 0


def _related_sources(repo: Path, project: str, changed: list[str]) -> list[str]:
    return [p[len(project) + 1:] for p in changed
            if p.startswith(project + "/") and (repo / p).exists()
            and p.endswith((".ts", ".tsx", ".js", ".jsx"))]


def _vitest(repo: Path) -> str:
    found = _run(["yarn", "bin", "vitest"], cwd=repo)
    path = found.stdout.strip().splitlines()[-1] if found.stdout.strip() else ""
    if found.returncode != 0 or not path:
        raise InfraError(f"cannot locate vitest: {_tail(found, 3)}")
    return path


def _run_tests(vitest: str, workdir: Path, args: list[str], log: Path) -> gate.TestRun:
    report = log.with_suffix(".json")
    report.unlink(missing_ok=True)
    proc = _run([vitest, *args, "--reporter=default", "--reporter=json",
                 f"--outputFile.json={report}"], cwd=workdir, timeout=3600)
    log.write_text(proc.stdout + proc.stderr)
    data = _json_or_none(report.read_text()) if report.exists() else None
    return gate.TestRun.from_report(proc.returncode == 0, data, str(workdir))


def _at_base(repo: Path, project: str, base: str, cmd: list[str]) -> subprocess.CompletedProcess:
    tree = _base_worktree(repo, base)
    try:
        return _run(cmd, cwd=tree / project, timeout=1800)
    finally:
        _run(["git", "worktree", "remove", "--force", str(tree)], cwd=repo)


def _base_worktree(repo: Path, base: str) -> Path:
    tree = repo.parent / f".{repo.name}-gate-base"
    _run(["git", "worktree", "remove", "--force", str(tree)], cwd=repo)
    shutil.rmtree(tree, ignore_errors=True)
    _run(["git", "worktree", "prune"], cwd=repo)
    added = _run(["git", "worktree", "add", "--detach", str(tree), base], cwd=repo)
    if added.returncode != 0:
        raise InfraError(f"cannot check out the base {base} beside the clone: {_tail(added, 3)}")
    for modules in [repo / "node_modules", *repo.glob("projects/*/node_modules")]:
        if not modules.is_dir():
            continue
        link = tree / modules.relative_to(repo)
        if link.parent.is_dir() and not link.exists():
            link.symlink_to(modules)
    return tree


def _test_without_change(repo: Path, project: str, base: str, vitest: str,
                         failures: frozenset[str], changed: list[str], log: Path) -> gate.TestRun | None:
    tree = _base_worktree(repo, base)
    try:
        files = [f for f in gate.failing_test_files(failures)
                 if not Path(f).is_absolute() and (tree / project / f).exists()]
        if files:
            args = ["run", *files]
        elif gate.UNNAMED_FAILURE in failures:
            sources = _related_sources(tree, project, changed)
            if not sources:
                return None
            args = ["related", "--run", "--passWithNoTests", *sources]
        else:
            return None
        return _run_tests(vitest, tree / project, args, log)
    finally:
        _run(["git", "worktree", "remove", "--force", str(tree)], cwd=repo)


def _go_files(project: str, changed: list[str]) -> list[str]:
    prefix = "" if project in ("", ".") else project + "/"
    return [p for p in changed if p.startswith(prefix) and p.endswith(".go")]


def _unformatted(repo: Path, files: list[str], base: str) -> tuple[list[str], list[str]]:
    """(files where gofmt would rewrite a line the change wrote, files already unformatted before it)."""
    present = [p for p in files if (repo / p).exists()]
    if not present:
        return [], []
    out = _run(["gofmt", "-l", *present], cwd=repo)
    if out.returncode:
        return [f"gofmt cannot read the changed files: {_tail(out, 2)}"], []
    hunks = gate.diff_hunks(_run(["git", "diff", "-U0", f"{base}..HEAD", "--", *present], cwd=repo).stdout)
    changed, inherited = [], []
    for path in out.stdout.split():
        after = (repo / path).read_text()
        after_formatted = _gofmt(after)
        shown = _run(["git", "show", f"{base}:{path}"], cwd=repo)
        base_formatted = _gofmt(shown.stdout) if shown.returncode == 0 else None
        before = (shown.stdout, base_formatted) if base_formatted is not None else None
        if after_formatted is None or gate.formatting_is_the_changes(
                (after, after_formatted), before, hunks.get(path, [])):
            changed.append(path)
        else:
            inherited.append(path)
    return changed, inherited


def _gofmt(source: str) -> str | None:
    """gofmt's output for the source, or None if gofmt cannot parse it."""
    proc = subprocess.run(["gofmt"], input=source, capture_output=True, text=True, timeout=120)
    return proc.stdout if proc.returncode == 0 else None


def _constrained_references(repo: Path, project: str, task: Task) -> list[str]:
    root = repo / project
    symbols = {m.split(".")[-1] for f in task.findings
               for m in re.findall(r"`([^`]+)`", f.message)}
    if not symbols:
        return []
    pattern = re.compile(r"\b(" + "|".join(map(re.escape, sorted(symbols))) + r")\b")
    hits = []
    for path in sorted(root.rglob("*.go")):
        if "/vendor/" in path.as_posix():
            continue
        text = path.read_text(errors="replace")
        if not (gate.GO_BUILD_CONSTRAINT.search(text) or gate.GO_PLATFORM_FILE.search(path.name)):
            continue
        match = pattern.search(text)
        if match:
            hits.append(f"`{match.group(1)}` is still referenced from "
                        f"{path.relative_to(repo).as_posix()}, which this build does not compile")
    return hits


def _go_test(workdir: Path, packages: list[str], log: Path) -> gate.TestRun:
    proc = _run(["go", "test", "-vet=off", "-race", "-json", *packages], cwd=workdir, timeout=3600)
    log.write_text(proc.stdout + proc.stderr)
    return gate.TestRun.from_go_test(proc.returncode == 0, proc.stdout)


def _verify_go(repo: Path, project: str, changed: list[str], base: str,
               raw_dir: Path, task: Task) -> tuple[list[str], list[str], str | None]:
    profile = repo_profile.load()
    problems, checks = _profile_checks(repo, profile)
    if problems:
        return problems, checks, None
    root = repo / project
    if task.category == DEAD_CODE:
        stranded = _constrained_references(repo, project, task)
        if stranded:
            return stranded[:3], checks, None
        checks.append("no removed symbol is referenced from a build-constrained or platform file")
    build, vet = (list(c) for c in gate.GO_CHECKS)
    built = _run(build, cwd=root, timeout=1800)
    if built.returncode != 0:
        base_built = _at_base(repo, project, base, build)
        if base_built.returncode != 0:
            return [], checks, ("`go build ./...` fails both with and without the change, so its "
                                f"diagnostics say nothing about the change: {_tail(built, 3)}")
        return [f"`go build ./...` fails: {_tail(built)}"], checks, None
    checks.append("`go build ./...` passes")

    vetted = _run(vet, cwd=root, timeout=1800)
    if vetted.returncode == 0:
        checks.append("`go vet ./...` passes")
    else:
        if _at_base(repo, project, base, build).returncode != 0:
            return [], checks, "the code does not compile without the change, so `go vet` cannot be compared"
        base_vetted = _at_base(repo, project, base, vet)
        before = base_vetted.stdout + base_vetted.stderr if base_vetted.returncode != 0 else ""
        if base_vetted.returncode != 0 and not any(d.file for d in gate.parse_go_diagnostics(before)):
            if gate.looks_like_toolchain_failure(before):
                raise InfraError(f"`go vet ./...` could not run without the change: {_tail(base_vetted, 3)}")
            return [], checks, ("`go vet ./...` fails without the change, with nothing a change "
                                f"could be compared against: {_tail(base_vetted, 3)}")
        diff = _run(["git", "diff", "-U0", f"{base}..HEAD", "--", "*.go"], cwd=repo).stdout
        prefix = "" if project in ("", ".") else project.rstrip("/") + "/"
        added = gate.new_go_diagnostics(vetted.stdout + vetted.stderr, before,
                                        gate.diff_hunks(diff, prefix))
        if added:
            return [f"`go vet ./...` fails: {'; '.join(added[:3])}"], checks, None
        checks.append(f"`go vet ./...` reports only what it already reports without the change "
                      f"({len(gate.parse_go_diagnostics(before))}), none on a line the change wrote")

    files = _go_files(project, changed)
    unformatted, inherited = _unformatted(repo, files, base)
    if unformatted:
        return [f"not gofmt-formatted where the change wrote: {', '.join(unformatted[:5])}"], checks, None
    checks.append("every line the change wrote is gofmt-formatted"
                  + (f" ({', '.join(inherited[:3])} already unformatted elsewhere before it)" if inherited else ""))

    if not files:
        checks.append("tests not run: no Go file changed")
        return [], checks, None
    _profile_setup(repo, profile)
    packages = ["./..."]
    raw_dir.mkdir(parents=True, exist_ok=True)
    first = _go_test(root, packages, raw_dir / "tests-change.log")
    if first.ok:
        checks.append("`go test -vet=off -race ./...` passes for the whole module" if first.passed
                      else "no test ran: the module has none, or every one was skipped")
        return [], checks, None
    again = _go_test(root, packages, raw_dir / "tests-change-rerun.log")
    tree = _base_worktree(repo, base)
    try:
        base_run = _go_test(tree / project, packages, raw_dir / "tests-base.log")
    finally:
        _run(["git", "worktree", "remove", "--force", str(tree)], cwd=repo)
    verdict = gate.judge_tests([first, again], base_run)
    if verdict.refuses:
        return [verdict.describe()], checks, None
    if verdict.already_broken:
        checks.append(verdict.describe_already_broken())
        return [], checks, None
    return [], checks, f"{verdict.describe()}; logs in {raw_dir}"


def _verify(repo: Path, project: str, changed: list[str], base: str,
            raw_dir: Path, lang: str, task: Task) -> tuple[list[str], list[str], str | None]:
    """Returns (problems with the change, checks that ran, why no verdict was reached)."""
    if lang == "go":
        return _verify_go(repo, project, changed, base, raw_dir, task)
    return _verify_ts(repo, project, changed, base, raw_dir)


def _verify_ts(repo: Path, project: str, changed: list[str], base: str,
               raw_dir: Path) -> tuple[list[str], list[str], str | None]:
    """Returns (problems with the change, checks that ran, why no verdict was reached)."""
    profile = repo_profile.load()
    problems, checks = _profile_checks(repo, profile)
    if problems:
        return problems, checks, None

    sources = _related_sources(repo, project, changed)
    if not sources:
        checks.append("tests not run: no remaining TS/JS file changed")
        return [], checks, None
    _profile_setup(repo, profile)

    raw_dir.mkdir(parents=True, exist_ok=True)
    vitest = _vitest(repo / project)
    related = ["related", "--run", "--passWithNoTests", *sources]
    first = _run_tests(vitest, repo / project, related, raw_dir / "tests-change.log")
    if first.ok:
        checks.append(f"vitest passes for tests related to {len(sources)} changed file(s)")
        return [], checks, None

    again = _run_tests(vitest, repo / project, related, raw_dir / "tests-change-rerun.log")
    base_run = _test_without_change(repo, project, base, vitest, first.failures | again.failures,
                                    changed, raw_dir / "tests-base.log")
    verdict = gate.judge_tests([first, again], base_run)
    if verdict.refuses:
        return [verdict.describe()], checks, None
    if verdict.already_broken:
        checks.append(verdict.describe_already_broken())
        return [], checks, None
    return [], checks, f"{verdict.describe()}; logs in {raw_dir}"


def _evidence_config() -> "evidence.EvidenceConfig | None":
    return evidence.EvidenceConfig.from_profile(repo_profile.load().evidence)


def _touches_ui(project: str, changed: list[str]) -> bool:
    prefix = "" if project in ("", ".") else project.rstrip("/") + "/"
    return any(p.startswith(prefix) and p.endswith((".tsx", ".jsx", ".css", ".scss")) for p in changed)


def _render_evidence(repo: Path, project: str, base: str, config, kept: Path, out: Path,
                     changed: list[str]) -> tuple[list[str], list[str], dict | None]:
    """(problems, checks, summary): the agent's scenarios rendered without and with the change."""
    if not kept.is_dir():
        note = ["no before/after evidence: the change touches UI files and no scenarios were written"]
        return [], (note if _touches_ui(project, changed) else []), None
    project_dir = repo / project
    placed = evidence.place(kept, project_dir, config)
    try:
        seeded = _run(evidence.seed_command(config), cwd=project_dir, timeout=1200)
        if seeded.returncode != 0:
            shutil.rmtree(placed, ignore_errors=True)
            return [], [f"no before/after evidence: the seed failed: {_tail(seeded, 3)}"], None
        users = json.loads((placed / "users.json").read_text())
        scenarios = json.loads((placed / "scenarios.json").read_text())
    except (OSError, ValueError) as exc:
        shutil.rmtree(placed, ignore_errors=True)
        return [], [f"no before/after evidence: {type(exc).__name__}: {exc}"[:300]], None
    out.mkdir(parents=True, exist_ok=True)
    log = out / "servers.log"
    try:
        after = evidence.capture_side(config, project_dir, scenarios, users, out / "after", log)
    finally:
        shutil.rmtree(placed, ignore_errors=True)
    tree = _base_worktree(repo, base)
    try:
        evidence.place(kept, tree / project, config)
        before = evidence.capture_side(config, tree / project, scenarios, users, out / "before", log)
    finally:
        _run(["git", "worktree", "remove", "--force", str(tree)], cwd=repo)
    shots = evidence.compare(before, after, out / "before", out / "after", out / "diff")
    found = evidence.problems(shots)
    shown = sum(1 for s in shots if s.before and s.after)
    differ = sum(1 for s in shots if (s.changed_ratio or 0) > 0)
    check = (f"before/after: {shown} of {len(shots)} screenshot(s) rendered on both sides, "
             f"{differ} differ visibly")
    if not found:
        check += "; no new console errors or failed requests"
    summary = {"shots": [vars(s) for s in shots], "scenarios": scenarios,
               "files": {p.name: p.read_text(errors="replace")[:6000] for p in sorted(kept.iterdir())
                         if p.is_file() and p.suffix in (".ts", ".tsx", ".json")}}
    return found, [check], summary


def cmd_gate(args) -> int:
    repo = Path(args.repo_dir)
    task = Task.from_dict(json.loads(Path(args.task).read_text()))
    before = _read_findings(Path(args.before))
    diff = _run(["git", "diff", f"{args.base}..HEAD"], cwd=repo).stdout
    config = _evidence_config() if args.lang == "ts" else None
    kept = Path(args.raw_dir).parent / "evidence-src"
    if config:
        shutil.rmtree(kept, ignore_errors=True)
        evidence.stash(repo / args.project, config, kept)

    _run(["git", "checkout", "--", "."], cwd=repo)
    _run(["git", "clean", "-qfd"], cwd=repo)
    problems = gate.check_diff(diff, ("",) if args.project in ("", ".") else (args.project + "/",))
    stats = gate.parse_diff(diff)
    if config and (committed := evidence.committed(stats.files, args.project, config)):
        problems.append(f"commits the before/after evidence ({committed[0]}), which must stay out of the change")
    checks: list[str] = []
    after: list[Finding] | None = None
    infra = None
    evidence_summary = None
    if not problems:
        checks.append(f"diff confined to `{args.project or '.'}`, no suppression comments, "
                      "comment share within limit; uncommitted leftovers discarded")
        try:
            after, _ = run_detectors(repo, args.project, Path(args.raw_dir), args.lang)
            problems += gate.check_resolution(task, before, after, stats)
            if not problems:
                checks.append(gate.describe_resolution(args.lang))
                more, ran, inconclusive = _verify(repo, args.project, stats.files, args.base,
                                                  Path(args.raw_dir), args.lang, task)
                problems += more
                checks += ran
                if inconclusive:
                    infra = inconclusive
                elif not problems and config:
                    found, shown, evidence_summary = _render_evidence(
                        repo, args.project, args.base, config, kept,
                        Path(args.raw_dir).parent / "evidence", stats.files)
                    problems += found
                    checks += shown
        except (InfraError, OSError, subprocess.TimeoutExpired) as exc:
            infra = str(exc)

    def count(fs: list[Finding] | None) -> int | None:
        return None if fs is None else sum(1 for f in fs if f.category == task.category)

    passed = not problems and infra is None
    result = {"passed": passed, "problems": problems, "infra_error": infra,
              "checks": checks, "category": task.category,
              "category_before": count(before), "category_after": count(after),
              "evidence": evidence_summary}
    Path(args.out).write_text(json.dumps(result, indent=2))
    print(f"quality_gate passed={str(passed).lower()} category={task.category} "
          f"problems={len(problems)} infra={str(infra is not None).lower()}")
    for p in problems:
        print(f"quality_gate_problem detail={json.dumps(p)}")
    if infra:
        print(f"quality_gate_infra detail={json.dumps(infra)}")
    return 0 if passed else (2 if infra else 1)


def cmd_record(args) -> int:
    ledger_path = Path(args.ledger)
    ledger = Ledger.load(ledger_path)
    task = Task.from_dict(json.loads(Path(args.task).read_text()))
    today = date.today().isoformat()
    reason = args.reason or "unspecified"
    if args.outcome == "claimed":
        ledger.claim(task.ids, branch=args.branch, category=task.category, date=today)
    elif args.outcome == "failed":
        ledger.fail(task.ids, branch=args.branch, category=task.category,
                    date=today, reason=reason)
    else:
        ledger.interrupt(task.ids if args.inconclusive else [], branch=args.branch,
                         category=task.category, date=today, reason=reason)
    if args.tried_in and args.outcome != "claimed":
        ledger.mark_tried(task.ids, args.tried_in)
    ledger.save(ledger_path)
    print(f"quality_record outcome={args.outcome} findings={len(task.ids)}")
    parked = ledger.parked(task.ids) if args.outcome == "interrupted" else []
    if parked:
        print(f"quality_parked findings={len(parked)} detail={json.dumps(reason)} "
              f"note=\"interrupted {ledger_mod.MAX_INTERRUPTS} times; no longer planned\"")
    return 0


def render_pr_body(task: Task, gate_result: dict, summary: str, trunk: str,
                   card: str = "", testing: str = "") -> str:
    rows = "\n".join(
        f"| `{f.path}{':' + str(f.line) if f.line else ''}` | {f.message} | "
        f"{f.detector} `{f.id}` |"
        for f in task.findings)
    before, after = gate_result.get("category_before"), gate_result.get("category_after")
    movement = (f"`{task.category}` findings went from {before} to {after}."
                if before is not None and after is not None else "")
    checks = "\n".join(f"- {c}" for c in gate_result.get("checks", []))
    return f"""\
Automated quality run (`{task.category}`), stacked on the `{trunk}` trunk.

{summary.strip() or "No summary from the agent."}

### Findings addressed

| Where | Finding | Detector |
|---|---|---|
{rows}

### Checked on the night

{checks}

{movement}
{("### Testing" + chr(10) + chr(10) + testing + chr(10)) if testing else ""}
{card}

Draft for the month-end review. To reject it before then without breaking the
stack, add the `quality-rejected` label; its findings will not be attempted again.
"""


def cmd_pr_body(args) -> int:
    task = Task.from_dict(json.loads(Path(args.task).read_text()))
    gate_result = json.loads(Path(args.gate).read_text())
    summary = ""
    if args.report and Path(args.report).exists():
        report = _json_or_none(Path(args.report).read_text()) or {}
        summary = (report.get("output") or {}).get("summary", "")
    card = ""
    if args.before_raw and args.after_raw:
        card = scorecard.render(scorecard.load(Path(args.before_raw), args.lang),
                                scorecard.load(Path(args.after_raw), args.lang), args.lang)
    testing = ""
    if gate_result.get("evidence") is not None or any(
            c.startswith("no before/after evidence") for c in gate_result.get("checks", [])):
        testing = evidence.render_testing(gate_result.get("evidence"), gate_result.get("checks", []),
                                          args.pr, args.repo or "")
    sys.stdout.write(render_pr_body(task, gate_result, summary, args.trunk, card, testing))
    return 0


def cmd_evidence_assets(args) -> int:
    gate_result = json.loads(Path(args.gate).read_text())
    for local, name in evidence.assets(gate_result.get("evidence"), args.pr):
        print(f"{local}\t{name}")
    return 0


GATE_RESERVE_S = {"ts": 2400, "go": 600}
MIN_AGENT_S = 900
MAX_AGENT_S = 7200
MIN_TASK_USD = 3.0
MAX_TASK_USD = 50.0


def min_task_seconds(lang: str) -> int:
    return GATE_RESERVE_S[lang] + MIN_AGENT_S


def next_step(*, published: int, attempted: int, max_prs: int, max_attempts: int,
              elapsed_s: float, budget_s: float, spent_usd: float,
              budget_usd: float, lang: str = "ts") -> tuple[bool, str, int, float]:
    """Whether to start another task tonight: (go, reason, agent seconds, agent dollars)."""
    if published >= max_prs:
        return False, f"published {published} of {max_prs} PRs", 0, 0.0
    if attempted >= max_attempts:
        return False, f"attempted {attempted} tasks, the most one night may", 0, 0.0
    seconds = budget_s - elapsed_s - GATE_RESERVE_S[lang]
    if seconds < MIN_AGENT_S:
        return False, "not enough time left for another task and its gate", 0, 0.0
    dollars = budget_usd - spent_usd
    if dollars < MIN_TASK_USD:
        return False, f"spent ${spent_usd:.2f} of the ${budget_usd:.0f} nightly budget", 0, 0.0
    return True, "", int(min(MAX_AGENT_S, seconds)), round(min(MAX_TASK_USD, dollars), 2)


def cmd_next(args) -> int:
    spent = 0.0
    for report in args.report or []:
        data = _json_or_none(Path(report).read_text()) if Path(report).exists() else None
        spent += float((data or {}).get("cost_usd") or 0)
    go, reason, seconds, dollars = next_step(
        published=args.published, attempted=args.attempted, max_prs=args.max_prs,
        max_attempts=args.max_attempts, elapsed_s=args.elapsed, budget_s=args.budget_s,
        spent_usd=spent, budget_usd=args.budget_usd, lang=args.lang)
    print(f"go {seconds} {dollars}" if go else f"stop {reason} (spent ${spent:.2f})")
    return 0


def cmd_rules(args) -> int:
    sys.stdout.write("\n".join(f"- {rule}" for rule in gate.describe_rules(args.project, args.lang,
                                                                      repo_profile.load().checks))
                     + "\n")
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)

    d = sub.add_parser("detect")
    d.add_argument("--repo-dir", required=True)
    d.add_argument("--project", required=True)
    d.add_argument("--raw-dir", required=True)
    d.add_argument("--out", required=True)
    d.add_argument("--lang", choices=("ts", "go"), default="ts")
    d.set_defaults(fn=cmd_detect)

    r = sub.add_parser("refresh")
    r.add_argument("--repo", required=True)
    r.add_argument("--branch-prefix", required=True)
    r.add_argument("--ledger", required=True)
    r.set_defaults(fn=cmd_refresh)

    pl = sub.add_parser("plan")
    pl.add_argument("--findings", required=True)
    pl.add_argument("--ledger", required=True)
    pl.add_argument("--out", required=True)
    pl.add_argument("--skip-tried-in",
                    help="a night's id; findings that night already tried are not planned")
    pl.add_argument("--lang", choices=("ts", "go"), default="ts")
    pl.set_defaults(fn=cmd_plan)

    g = sub.add_parser("gate")
    g.add_argument("--repo-dir", required=True)
    g.add_argument("--project", required=True)
    g.add_argument("--task", required=True)
    g.add_argument("--before", required=True)
    g.add_argument("--base", required=True)
    g.add_argument("--raw-dir", required=True)
    g.add_argument("--out", required=True)
    g.add_argument("--lang", choices=("ts", "go"), default="ts")
    g.set_defaults(fn=cmd_gate)

    rec = sub.add_parser("record")
    rec.add_argument("--ledger", required=True)
    rec.add_argument("--task", required=True)
    rec.add_argument("--branch", required=True)
    rec.add_argument("--outcome", choices=("claimed", "failed", "interrupted"), required=True)
    rec.add_argument("--reason")
    rec.add_argument("--inconclusive", action="store_true",
                     help="the gate judged the change and could not decide; counts toward parking")
    rec.add_argument("--tried-in",
                     help="the night loop's id; the findings are not planned again that night")
    rec.set_defaults(fn=cmd_record)

    b = sub.add_parser("pr-body")
    b.add_argument("--task", required=True)
    b.add_argument("--gate", required=True)
    b.add_argument("--trunk", required=True)
    b.add_argument("--report")
    b.add_argument("--before-raw", help="the night's detector output before the change")
    b.add_argument("--after-raw", help="the gate's detector output after the change")
    b.add_argument("--lang", choices=("ts", "go"), default="ts")
    b.add_argument("--pr", help="the PR number, for the evidence image URLs")
    b.add_argument("--repo", help="owner/name, for the evidence image URLs")
    b.set_defaults(fn=cmd_pr_body)

    nx = sub.add_parser("next")
    nx.add_argument("--published", type=int, required=True)
    nx.add_argument("--attempted", type=int, required=True)
    nx.add_argument("--max-prs", type=int, required=True)
    nx.add_argument("--max-attempts", type=int, required=True)
    nx.add_argument("--elapsed", type=float, required=True)
    nx.add_argument("--budget-s", type=float, required=True)
    nx.add_argument("--budget-usd", type=float, required=True)
    nx.add_argument("--report", action="append", help="tonight's agent reports, to sum their cost")
    nx.add_argument("--lang", choices=("ts", "go"), default="ts")
    nx.set_defaults(fn=cmd_next)

    ea = sub.add_parser("evidence-assets", help="list the images a PR shows, with their asset names")
    ea.add_argument("--gate", required=True)
    ea.add_argument("--pr", required=True)
    ea.set_defaults(fn=cmd_evidence_assets)

    ep = sub.add_parser("evidence-preview", help="render the agent's scenarios on the change alone")
    ep.add_argument("--repo-dir", required=True)
    ep.add_argument("--out", default="/tmp/quality-evidence-preview")
    ep.set_defaults(fn=cmd_evidence_preview)

    pr = sub.add_parser("profile", help="print the project and language for the shell runner")
    pr.add_argument("--shell", action="store_true", required=True)
    pr.set_defaults(fn=cmd_profile)

    ins = sub.add_parser("install", help="install the project's dependencies, as its profile says")
    ins.add_argument("--repo-dir", required=True)
    ins.set_defaults(fn=cmd_install)

    mt = sub.add_parser("min-task-seconds", help="the least time one task and its gate need")
    mt.add_argument("--lang", choices=("ts", "go"), default="ts")
    mt.set_defaults(fn=lambda a: print(min_task_seconds(a.lang)) or 0)

    ru = sub.add_parser("rules")
    ru.add_argument("--project", required=True)
    ru.add_argument("--lang", choices=("ts", "go"), default="ts")
    ru.set_defaults(fn=cmd_rules)

    args = p.parse_args()
    return args.fn(args)


if __name__ == "__main__":
    raise SystemExit(main())
