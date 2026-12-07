"""The quality work source: detect, refresh, plan, gate, record, pr-body.

nightly-desloppify.sh calls one subcommand per step when
DESLOP_SOURCE=quality, passing the project, branch prefix and trunk it
owns. Each step reads and writes JSON on the PVC, so a step can be rerun
by hand against the files a night left behind.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

import evidence  # noqa: E402
import procs  # noqa: E402
import proofs  # noqa: E402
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
import planner  # noqa: E402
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


def _shell(command: str, repo: Path, timeout: int = 1800, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    """A profile command, run with bash from the repository root."""
    return _run(["bash", "-c", command], cwd=repo, timeout=timeout, env=env)


def _run_checks(repo: Path, commands: tuple[str, ...], env: dict[str, str] | None = None) -> tuple[list[str], list[str]]:
    """(problems, checks that ran) for profile checks, run in order from the repo root; the first failure stops them."""
    for command in commands:
        step = _shell(command, repo, timeout=2400, env=env)
        if step.returncode != 0:
            return [f"`{command}` fails: {_tail(step)}"], []
    return [], ([", ".join(f"`{c}`" for c in commands) + " pass"] if commands else [])


def _profile_checks(repo: Path, profile: repo_profile.Profile) -> tuple[list[str], list[str]]:
    return _run_checks(repo, profile.checks)


COULD_NOT_RUN = 75


def _run_check_after_setup(command: str, where: Path, base: str) -> tuple[str, subprocess.CompletedProcess]:
    """Run one check that needs the test services and name its result: passed, failed, or could_not_run."""
    step = _shell(command, where, timeout=2400, env={"QUALITY_BASE": base})
    if step.returncode == 0:
        return "passed", step
    return ("could_not_run" if step.returncode == COULD_NOT_RUN else "failed"), step


def _checks_after_setup(repo: Path, profile: repo_profile.Profile, base: str) -> tuple[list[str], list[str]]:
    """The checks that need the test services, which see the change's base as $QUALITY_BASE.

    Only a check that fails with the change and passes without it refuses the change. One that
    could not run (exit 75), or that fails without the change too, means CI would fail whatever
    the change did: no verdict and no PR. The base is compared with the test services as the change
    set them up (its migrations and Hasura metadata), so a change to those is judged by them on both
    sides; and a check that only looks at the changed files passes on the base, having none to look at."""
    for command in profile.checks_after_setup:
        result, step = _run_check_after_setup(command, repo, base)
        if result == "passed":
            continue
        if result == "could_not_run":
            raise InfraError(f"`{command}` could not run: {_tail(step, 4)}")
        tree = _base_worktree(repo, base)
        try:
            without_result, without = _run_check_after_setup(command, tree, base)
        finally:
            _run(["git", "worktree", "remove", "--force", str(tree)], cwd=repo)
        if without_result != "passed":
            raise InfraError(f"`{command}` fails without the change too, so CI fails on the base "
                             f"({base[:12]}) and no change can pass until it is fixed: {_tail(without, 4)}")
        return [f"`{command}` fails with the change and passes without it, as CI would: {_tail(step)}"], []
    checks = profile.checks_after_setup
    return [], ([", ".join(f"`{c}`" for c in checks) + " pass, as in CI"] if checks else [])


def _test_selection(profile: repo_profile.Profile, sources: list[str]) -> list[str]:
    """The tests to run for a change: CI's own selection when the profile names it, else the related ones."""
    if profile.tests_changed_since:
        return [*gate.VITEST_CHANGED, profile.tests_changed_since, "--passWithNoTests"]
    return [*gate.VITEST_RELATED, "--passWithNoTests", *sources]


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
    line = config.ignore_line(profile.project_dir)
    exclude = repo / ".git" / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    existing = exclude.read_text().splitlines() if exclude.exists() else []
    if line not in existing:
        exclude.write_text("\n".join(existing + [line]) + "\n")


def cmd_evidence_preview(args) -> int:
    """Render the agent's scenarios without its change and with it, so it can look before the gate does."""
    profile = repo_profile.load()
    config = evidence.EvidenceConfig.from_profile(profile.evidence)
    if not config:
        print("this project has no evidence configuration")
        return 1
    base, out = os.environ.get(proofs.BASE_ENV), os.environ.get(evidence.PREVIEW_ENV)
    if not base or not out:
        print(f"{proofs.BASE_ENV} and {evidence.PREVIEW_ENV} must be set: the runner sets them for each run")
        return 1
    repo = Path(args.repo_dir)
    signal.signal(signal.SIGTERM, _exit_on_signal)
    signal.signal(signal.SIGHUP, _exit_on_signal)
    try:
        rendered = evidence.preview(repo / profile.project_dir, Path(base) / profile.project_dir, config, Path(out),
                                    evidence.version(_working_tree(repo), repo / profile.project_dir / config.dir))
    except (evidence.NoEvidence, evidence.Inconclusive, InfraError) as exc:
        print(f"no evidence: {exc}")
        return 1
    if rendered.status != "compared":
        print(f"no evidence: {rendered.reason}")
        return 1
    print(evidence.describe_preview(rendered))
    return 0


def _working_tree(repo: Path) -> str:
    """The git tree of the checkout as it stands, uncommitted and untracked files included, ignored ones not."""
    with tempfile.TemporaryDirectory() as tmp:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(tmp, "index"))}
        for cmd in (["git", "read-tree", "HEAD"], ["git", "add", "-A"], ["git", "write-tree"]):
            try:
                step = procs.run_group(cmd, 300, cwd=repo, env=env)
            except subprocess.TimeoutExpired as exc:
                raise InfraError(f"{' '.join(cmd)} timed out") from exc
            if step.returncode != 0:
                raise InfraError(f"{' '.join(cmd)} failed: {step.stderr.strip()[-300:]}")
    return step.stdout.strip()


def cmd_base_check(args) -> int:
    """Whether the base itself passes the checks that need the test services. A base that fails one
    would fail every change on it in CI, so the night stops instead of spending agents on it."""
    profile = repo_profile.load()
    if not profile.checks_after_setup:
        return 0
    repo = Path(args.repo_dir)
    try:
        _profile_setup(repo, profile)
        base = _run(["git", "rev-parse", "HEAD"], cwd=repo).stdout.strip()
        for command in profile.checks_after_setup:
            result, step = _run_check_after_setup(command, repo, base)
            if result == "could_not_run":
                print(f"`{command}` could not run on the base: {_tail(step, 4)}")
                return 3
            if result == "failed":
                print(f"the base ({base[:12]}) fails `{command}`, so CI fails every change on it: {_tail(step, 4)}")
                return 3
    except InfraError as exc:
        print(f"the base could not be checked: {exc}")
        return 3
    return 0


def cmd_ci_checks(args) -> int:
    """Run the profile's checks that need the test services, as the gate will, against $QUALITY_BASE."""
    profile = repo_profile.load()
    base = os.environ.get("QUALITY_BASE")
    if not profile.checks_after_setup:
        print("this project has no checks that need the test services")
        return 0
    if not base:
        print("QUALITY_BASE is not set: the runner sets it to the commit your change is based on")
        return 1
    repo = Path(args.repo_dir)
    try:
        _profile_setup(repo, profile)
        problems, ran = _checks_after_setup(repo, profile, base)
    except InfraError as exc:
        print(f"no verdict: {exc}")
        return 1
    for line in problems or ran:
        print(line)
    return 1 if problems else 0


def _exit_on_signal(signum, _frame):
    raise SystemExit(128 + signum)


def cmd_evidence_clear(args) -> int:
    profile = repo_profile.load()
    config = evidence.EvidenceConfig.from_profile(profile.evidence)
    if config:
        evidence.clear(Path(args.repo_dir) / profile.project_dir, config)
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


def _run(cmd: list[str], cwd: Path, timeout: int = 1800, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    return procs.run_group(cmd, timeout, cwd=cwd, env={**os.environ, "DO_NOT_TRACK": "1", **(env or {})})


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


def recently_changed(repo: Path, upstream: str, days: int) -> frozenset[str]:
    """Files the upstream branch's own commits added or changed in the last `days` days, never the quality trunk's."""
    log = _run(["git", "log", upstream, "--first-parent", "--diff-merges=first-parent",
                f"--since={days} days ago", "--name-only", "--format="], cwd=repo)
    if log.returncode != 0:
        raise InfraError(f"cannot read {upstream}'s recent history: {_tail(log, 3)}")
    return frozenset(line for line in log.stdout.splitlines() if line)


def cmd_plan(args) -> int:
    ledger = Ledger.load(Path(args.ledger))
    findings = _read_findings(Path(args.findings))
    settling = planner.settling(findings, recently_changed(Path(args.repo_dir), args.upstream,
                                                         planner.FRESH_DAYS))
    if settling:
        print(f"quality_plan_settling findings={len(settling)} files={len({f.path for f in settling})} "
              f"days={planner.FRESH_DAYS}")
    task = plan(findings, ledger, ENABLED_BY_LANG[args.lang],
                tried_in=args.skip_tried_in, held=frozenset(f.id for f in settling))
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


def _base_worktree(repo: Path, base: str, purpose: str = "gate") -> Path:
    tree = repo.parent / f".{repo.name}-{purpose}-base"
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
            args = [*gate.VITEST_RELATED, "--passWithNoTests", *sources]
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
    proc = _run([*gate.GO_TEST, "-json", *packages], cwd=workdir, timeout=3600)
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
    build, vet = list(gate.GO_BUILD), list(gate.GO_VET)
    built = _run(build, cwd=root, timeout=1800)
    if built.returncode != 0:
        base_built = _at_base(repo, project, base, build)
        if base_built.returncode != 0:
            return [], checks, (f"`{gate.command(gate.GO_BUILD)}` fails both with and without the change, so its "
                                f"diagnostics say nothing about the change: {_tail(built, 3)}")
        return [f"`{gate.command(gate.GO_BUILD)}` fails: {_tail(built)}"], checks, None
    checks.append(f"`{gate.command(gate.GO_BUILD)}` passes")

    vetted = _run(vet, cwd=root, timeout=1800)
    if vetted.returncode == 0:
        checks.append(f"`{gate.command(gate.GO_VET)}` passes")
    else:
        if _at_base(repo, project, base, build).returncode != 0:
            return [], checks, "the code does not compile without the change, so `go vet` cannot be compared"
        base_vetted = _at_base(repo, project, base, vet)
        before = base_vetted.stdout + base_vetted.stderr if base_vetted.returncode != 0 else ""
        if base_vetted.returncode != 0 and not any(d.file for d in gate.parse_go_diagnostics(before)):
            if gate.looks_like_toolchain_failure(before):
                raise InfraError(f"`{gate.command(gate.GO_VET)}` could not run without the change: {_tail(base_vetted, 3)}")
            return [], checks, (f"`{gate.command(gate.GO_VET)}` fails without the change, with nothing a change "
                                f"could be compared against: {_tail(base_vetted, 3)}")
        diff = _run(["git", "diff", "-U0", f"{base}..HEAD", "--", "*.go"], cwd=repo).stdout
        prefix = "" if project in ("", ".") else project.rstrip("/") + "/"
        added = gate.new_go_diagnostics(vetted.stdout + vetted.stderr, before,
                                        gate.diff_hunks(diff, prefix))
        if added:
            return [f"`{gate.command(gate.GO_VET)}` fails: {'; '.join(added[:3])}"], checks, None
        checks.append(f"`{gate.command(gate.GO_VET)}` reports only what it already reports without the change "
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
        checks.append(f"`{gate.command(gate.GO_TEST)} ./...` passes for the whole module" if first.passed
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
    if not sources and not profile.checks_after_setup and not profile.tests_changed_since:
        checks.append("tests not run: no remaining TS/JS file changed")
        return [], checks, None
    _profile_setup(repo, profile)
    problems, ran = _checks_after_setup(repo, profile, base)
    checks += ran
    if problems:
        return problems, checks, None
    if not sources and not profile.tests_changed_since:
        checks.append("tests not run: no remaining TS/JS file changed")
        return [], checks, None

    raw_dir.mkdir(parents=True, exist_ok=True)
    vitest = _vitest(repo / project)
    related = _test_selection(profile, sources)
    first = _run_tests(vitest, repo / project, related, raw_dir / "tests-change.log")
    if first.ok:
        checks.append(f"vitest passes for the tests CI runs (changed since {profile.tests_changed_since})"
                      if profile.tests_changed_since
                      else f"vitest passes for tests related to {len(sources)} changed file(s)")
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


def _base_project(repo: Path, base: str, project: str):
    @contextlib.contextmanager
    def opened():
        tree = _base_worktree(repo, base)
        try:
            yield tree / project
        finally:
            _run(["git", "worktree", "remove", "--force", str(tree)], cwd=repo)
    return opened


def opened_files(audit: Path) -> set[str]:
    """The files the agent's Read tool opened, from the run's audit log."""
    opened = set()
    for line in audit.read_text().splitlines() if audit.exists() else []:
        entry = _json_or_none(line) or {}
        if entry.get("tool") == "Read" and entry.get("allow"):
            path = (_json_or_none(entry.get("detail") or "") or {}).get("file_path")
            if path:
                opened.add(path)
    return opened


def _committed_tree(repo: Path) -> str:
    tree = _run(["git", "rev-parse", "HEAD^{tree}"], cwd=repo)
    if tree.returncode != 0:
        raise InfraError(f"cannot read the committed tree: {_tail(tree, 3)}")
    return tree.stdout.strip()


def gate_verdict(problems: list[str], infra: str | None, unproven: list[str]) -> tuple[str, str]:
    """(outcome, reason). A definite problem with the change outweighs a step that could not run,
    which outweighs claims the agent did not prove."""
    if problems:
        return "failed", problems[0]
    if infra:
        return "interrupted", infra
    if unproven:
        return "unproven", unproven[0]
    return "passed", ""


def cmd_base_tree(args) -> int:
    """A checkout of the base beside the clone, for the agent to compare its change with."""
    print(_base_worktree(Path(args.repo_dir), args.base, "agent"))
    return 0


def _prove(repo: Path, base: str, report: Path) -> list[proofs.Proof]:
    claims = proofs.load(_json_or_none(report.read_text()) if report.exists() else None)
    if not claims:
        return []
    tree = _base_worktree(repo, base, "proof")
    try:
        return proofs.prove(claims, repo, tree)
    finally:
        _run(["git", "worktree", "remove", "--force", str(tree)], cwd=repo)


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
    proof_results: list[dict] = []
    unproven: list[str] = []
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
                if not problems and infra is None:
                    proven = _prove(repo, args.base, Path(args.report))
                    proof_results = [p.to_dict() for p in proven if p.proven]
                    infra = proofs.inconclusive(proven)
                    unproven = proofs.unproven(proven) if infra is None else []
                    if not unproven and infra is None:
                        checks.append(f"each of the agent's {len(proven)} claim(s) is backed by a program "
                                      "the runner ran against the change")
                if not problems and infra is None and not unproven and config:
                    started = time.monotonic()
                    status = "error"
                    try:
                        rendered = evidence.judge(kept, repo / args.project,
                                                 _base_project(repo, args.base, args.project), config,
                                                 Path(args.raw_dir).parent / "evidence",
                                                 evidence.ui_files(repo, args.project, stats.files, config))
                        status = rendered.status
                    finally:
                        print(f"quality_evidence status={status} "
                              f"elapsed_s={time.monotonic() - started:.0f}")
                    if rendered.status == "inconclusive":
                        infra = f"before/after evidence inconclusive: {rendered.reason}"
                    elif rendered.status == "no_evidence":
                        unproven.append(f"the change touches UI files: {rendered.check()}")
                    elif rendered.status != "not_applicable":
                        problems += rendered.problems
                        checks.append(rendered.check())
                        evidence_summary = rendered.summary
                        screens = evidence.screens_from(
                            _json_or_none(Path(args.report).read_text()) if Path(args.report).exists() else None)
                        evidence.attach_screens(rendered.summary, screens)
                        unlooked = evidence.screens_problems(
                            rendered.summary["shots"], screens, opened_files(Path(args.audit)),
                            evidence.Manifest.read(Path(args.preview)),
                            evidence.version(_committed_tree(repo), kept))
                        unproven += unlooked
                        if not unlooked:
                            checks.append("the agent previewed the committed change, opened the before, after "
                                          "and diff image of every compared page, and what it says changed "
                                          "matches the diff it was shown")
        except (InfraError, OSError, subprocess.TimeoutExpired) as exc:
            infra = str(exc)

    def count(fs: list[Finding] | None) -> int | None:
        return None if fs is None else sum(1 for f in fs if f.category == task.category)

    outcome, reason = gate_verdict(problems, infra, unproven)
    passed = outcome == "passed"
    result = {"passed": passed, "outcome": outcome, "reason": reason,
              "problems": problems, "infra_error": infra,
              "unproven": unproven,
              "checks": checks, "category": task.category,
              "category_before": count(before), "category_after": count(after),
              "evidence": evidence_summary, "proofs": proof_results}
    Path(args.out).write_text(json.dumps(result, indent=2))
    print(f"quality_gate passed={str(passed).lower()} category={task.category} "
          f"problems={len(problems)} infra={str(infra is not None).lower()}")
    for p in problems:
        print(f"quality_gate_problem detail={json.dumps(p)}")
    if infra:
        print(f"quality_gate_infra detail={json.dumps(infra)}")
    for u in unproven:
        print(f"quality_gate_unproven detail={json.dumps(u)}")
    return 0 if passed else 1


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
    elif args.outcome == "unproven":
        ledger.unproven(task.ids, branch=args.branch, category=task.category,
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


def render_pr_body(task: Task, gate_result: dict, trunk: str,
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

### What the agent proved

{proofs.render(gate_result.get("proofs", []))}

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
    card = ""
    if args.before_raw and args.after_raw:
        card = scorecard.render(scorecard.load(Path(args.before_raw), args.lang),
                                scorecard.load(Path(args.after_raw), args.lang), args.lang)
    testing = ""
    if gate_result.get("evidence"):
        uploaded = set(Path(args.uploaded).read_text().split()) if args.uploaded else None
        testing = evidence.render_testing(gate_result["evidence"], args.pr, args.repo or "", uploaded)
    sys.stdout.write(render_pr_body(task, gate_result, args.trunk, card, testing))
    return 0


def cmd_evidence_assets(args) -> int:
    gate_result = json.loads(Path(args.gate).read_text())
    for local, name in evidence.assets(gate_result.get("evidence"), args.pr):
        print(f"{local}\t{name}")
    return 0


AGENT_S = 7200
MIN_TASK_USD = 3.0
MAX_TASK_USD = 50.0


def next_step(*, published: int, attempted: int, max_prs: int, max_attempts: int,
              spent_usd: float, budget_usd: float) -> tuple[bool, str, int, float]:
    """Whether to start another task tonight: (go, reason, agent seconds, agent dollars)."""
    if published >= max_prs:
        return False, f"published {published} of {max_prs} PRs", 0, 0.0
    if attempted >= max_attempts:
        return False, f"attempted {attempted} tasks, the most one night may", 0, 0.0
    dollars = budget_usd - spent_usd
    if dollars < MIN_TASK_USD:
        return False, f"spent ${spent_usd:.2f} of the ${budget_usd:.0f} nightly budget", 0, 0.0
    return True, "", AGENT_S, round(min(MAX_TASK_USD, dollars), 2)


def cmd_next(args) -> int:
    spent = 0.0
    for report in args.report or []:
        data = _json_or_none(Path(report).read_text()) if Path(report).exists() else None
        spent += float((data or {}).get("cost_usd") or 0)
    go, reason, seconds, dollars = next_step(
        published=args.published, attempted=args.attempted, max_prs=args.max_prs,
        max_attempts=args.max_attempts, spent_usd=spent, budget_usd=args.budget_usd)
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
    pl.add_argument("--repo-dir", required=True, help="the clone whose upstream history is read")
    pl.add_argument("--upstream", required=True,
                    help="the branch whose recent changes may be groundwork, e.g. origin/main")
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
    g.add_argument("--report", required=True, help="the agent's report, whose claims the gate proves")
    g.add_argument("--audit", required=True, help="the run's audit log, which shows what the agent looked at")
    g.add_argument("--preview", required=True, help="the run's preview directory, which shows what the agent rendered")
    g.set_defaults(fn=cmd_gate)

    bt = sub.add_parser("base-tree", help="check out the base beside the clone and print its path")
    bt.add_argument("--repo-dir", required=True)
    bt.add_argument("--base", required=True)
    bt.set_defaults(fn=cmd_base_tree)

    rec = sub.add_parser("record")
    rec.add_argument("--ledger", required=True)
    rec.add_argument("--task", required=True)
    rec.add_argument("--branch", required=True)
    rec.add_argument("--outcome", choices=("claimed", "failed", "interrupted", "unproven"), required=True)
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
    b.add_argument("--before-raw", help="the night's detector output before the change")
    b.add_argument("--after-raw", help="the gate's detector output after the change")
    b.add_argument("--lang", choices=("ts", "go"), default="ts")
    b.add_argument("--pr", help="the PR number, for the evidence image URLs")
    b.add_argument("--repo", help="owner/name, for the evidence image URLs")
    b.add_argument("--uploaded", help="a file listing the evidence images uploaded, one asset name per line")
    b.set_defaults(fn=cmd_pr_body)

    mu = sub.add_parser("min-task-usd", help="the least spend a task is started with")
    mu.set_defaults(fn=lambda a: print(MIN_TASK_USD) or 0)

    nx = sub.add_parser("next")
    nx.add_argument("--published", type=int, required=True)
    nx.add_argument("--attempted", type=int, required=True)
    nx.add_argument("--max-prs", type=int, required=True)
    nx.add_argument("--max-attempts", type=int, required=True)
    nx.add_argument("--budget-usd", type=float, required=True)
    nx.add_argument("--report", action="append", help="tonight's agent reports, to sum their cost")
    nx.set_defaults(fn=cmd_next)

    ea = sub.add_parser("evidence-assets", help="list the images a PR shows, with their asset names")
    ea.add_argument("--gate", required=True)
    ea.add_argument("--pr", required=True)
    ea.set_defaults(fn=cmd_evidence_assets)

    bc = sub.add_parser("base-check", help="whether the base passes the checks that need the test services")
    bc.add_argument("--repo-dir", required=True)
    bc.set_defaults(fn=cmd_base_check)

    cc = sub.add_parser("ci-checks", help="run the checks that need the test services, as the gate will")
    cc.add_argument("--repo-dir", required=True)
    cc.set_defaults(fn=cmd_ci_checks)

    ep = sub.add_parser("evidence-preview", help="render the agent's scenarios without its change and with it")
    ep.add_argument("--repo-dir", required=True)
    ep.set_defaults(fn=cmd_evidence_preview)

    ec = sub.add_parser("evidence-clear", help="remove the agent's evidence from a reused clone")
    ec.add_argument("--repo-dir", required=True)
    ec.set_defaults(fn=cmd_evidence_clear)

    pr = sub.add_parser("profile", help="print the project and language for the shell runner")
    pr.add_argument("--shell", action="store_true", required=True)
    pr.set_defaults(fn=cmd_profile)

    ins = sub.add_parser("install", help="install the project's dependencies, as its profile says")
    ins.add_argument("--repo-dir", required=True)
    ins.set_defaults(fn=cmd_install)


    ru = sub.add_parser("rules")
    ru.add_argument("--project", required=True)
    ru.add_argument("--lang", choices=("ts", "go"), default="ts")
    ru.set_defaults(fn=cmd_rules)

    args = p.parse_args()
    return args.fn(args)


if __name__ == "__main__":
    raise SystemExit(main())
