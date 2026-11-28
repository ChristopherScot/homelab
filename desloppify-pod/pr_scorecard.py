"""Scan each PR head in isolation and publish an immutable private scorecard."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import math
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time
import tempfile

ARTIFACT_BRANCH = "desloppify-scorecards"
START = "<!-- desloppify-scorecard:start -->"
END = "<!-- desloppify-scorecard:end -->"
PROJECT = "projects/webapp"
_deadline = float("inf")


def command(argv: list[str], *, cwd: Path | None = None, data: str | None = None,
            timeout=30, env: dict | None = None):
    remaining = _deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("scorecard publication exceeded its 15-minute budget")
    with subprocess.Popen(argv, cwd=cwd, text=True, env=env, start_new_session=True,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
        try:
            stdout, stderr = process.communicate(data, timeout=min(timeout, remaining))
        except BaseException:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.communicate()
            raise
        return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)


def api(repo: str, path: str, payload: dict | None = None, *, method="GET",
        missing_ok=False):
    args = ["gh", "api", f"repos/{repo}/{path}", "--method", method]
    if payload is not None:
        args += ["--input", "-"]
    out = command(args, data=json.dumps(payload) if payload is not None else None)
    if out.returncode:
        if missing_ok and "HTTP 404" in out.stderr:
            return None
        raise RuntimeError(f"GitHub {method} {path} failed (exit {out.returncode})")
    return json.loads(out.stdout)


def git(directory: Path, *args: str) -> str:
    out = command(["git", *args], cwd=directory)
    if out.returncode:
        raise RuntimeError(f"git {args[0]} failed (exit {out.returncode})")
    return out.stdout.strip()


def replace_section(body: str, section: str) -> str:
    if START not in body and END not in body:
        return body.rstrip() + "\n\n" + section + "\n"
    if body.count(START) != 1 or body.count(END) != 1:
        raise ValueError("ambiguous scorecard markers in PR body")
    start, end = body.index(START), body.index(END)
    if end < start:
        raise ValueError("reversed scorecard markers in PR body")
    return body[:start] + section + body[end + len(END):]


def read_state(directory: Path) -> tuple[dict, str]:
    raw = (directory / "state-typescript.json").read_bytes()
    state = json.loads(raw)
    if state.get("scan_path", "").rstrip("/") != PROJECT:
        raise ValueError("score state does not describe projects/webapp")
    for key in ("overall_score", "strict_score"):
        value = state.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not 0 <= value <= 100:
            raise ValueError(f"score state has no valid {key}")
    if not state.get("dimension_scores") or not state.get("last_scan"):
        raise ValueError("score state has no dimensions or scan timestamp")
    return state, hashlib.sha256(raw).hexdigest()


def render(state: dict, directory: Path, output: Path) -> None:
    from desloppify.app.output.scorecard import generate_scorecard

    previous = Path.cwd()
    try:
        os.chdir(directory)
        generate_scorecard(state, output)
    finally:
        os.chdir(previous)
    image = output.read_bytes()
    if not image.startswith(b"\x89PNG\r\n\x1a\n") or len(image) > 5_000_000:
        raise ValueError("renderer did not produce a usable PNG")


def publish_image(repo: str, image: bytes, manifest: dict) -> str:
    parent = api(repo, f"git/ref/heads/{ARTIFACT_BRANCH}", missing_ok=True)
    blob = api(repo, "git/blobs", {"encoding": "base64",
               "content": base64.b64encode(image).decode()}, method="POST")
    tree = api(repo, "git/trees", {"tree": [
        {"path": "scorecard.png", "mode": "100644", "type": "blob", "sha": blob["sha"]},
        {"path": "snapshot.json", "mode": "100644", "type": "blob",
         "content": json.dumps(manifest, indent=2) + "\n"},
    ]}, method="POST")
    commit = api(repo, "git/commits", {
        "message": f"Desloppify scorecard for {manifest['source_commit']}",
        "tree": tree["sha"],
        "parents": [parent["object"]["sha"]] if parent else [],
    }, method="POST")
    if parent:
        api(repo, f"git/refs/heads/{ARTIFACT_BRANCH}",
            {"sha": commit["sha"], "force": False}, method="PATCH")
    else:
        api(repo, "git/refs", {"ref": f"refs/heads/{ARTIFACT_BRANCH}",
                              "sha": commit["sha"]}, method="POST")
    return commit["sha"]


def eligible(pr: dict, repo: str, branch: str) -> bool:
    head = pr["head"]
    return (pr["state"] == "open" and head["repo"]["full_name"].lower() == repo.lower()
            and (head["ref"] == branch or head["ref"].startswith(branch + "-")))


def capture_baseline(state_dir: Path, baseline: Path) -> None:
    baseline.mkdir()
    for name in ("state-typescript.json", "config.json"):
        source = state_dir / name
        if source.exists():
            (baseline / name).write_bytes(source.read_bytes())
    (baseline / "captured").write_text("pre-session state\n")


def scan_snapshot(directory: Path, baseline: Path, source: str) -> tuple[bytes, dict]:
    if not (baseline / "captured").is_file():
        raise ValueError("pre-session score baseline is missing")
    with tempfile.TemporaryDirectory(prefix="scorecard-", dir=baseline.parent) as tmp:
        checkout = Path(tmp) / "checkout"
        git(directory, "worktree", "add", "--detach", str(checkout), source)
        try:
            isolated = checkout / ".desloppify"
            isolated.mkdir()
            for name in ("state-typescript.json", "config.json"):
                if (baseline / name).exists():
                    (isolated / name).write_bytes((baseline / name).read_bytes())
            initial = (isolated / "state-typescript.json").read_bytes() if (isolated / "state-typescript.json").exists() else b"{}"
            env = {**os.environ, "DESLOPPIFY_ROOT": str(checkout), "CI": "true"}
            log = baseline / f"scan-{source}.log"
            for args in (["yarn", "install", "--immutable"],
                         ["desloppify", "--lang", "typescript", "scan", "--path", PROJECT,
                          "--state", str(isolated / "state-typescript.json"),
                          "--profile", "full", "--no-badge"]):
                out = command(args, cwd=checkout, timeout=300, env=env)
                with log.open("a") as stream:
                    stream.write(out.stdout + out.stderr)
                if out.returncode:
                    raise RuntimeError(f"{args[0]} exited {out.returncode}; see {log}")
            if git(checkout, "status", "--porcelain", "--untracked-files=no"):
                raise ValueError("dependency setup or scan modified tracked source")
            state, digest = read_state(isolated)
            if state["last_scan"] == json.loads(initial).get("last_scan"):
                raise ValueError("scanner did not write a fresh scan")
            output = Path(tmp) / "scorecard.png"
            render(state, checkout, output)
            manifest = {"source_commit": source, "state_sha256": digest,
                        "baseline_sha256": hashlib.sha256(initial).hexdigest(),
                        "last_scan": state["last_scan"], "project": PROJECT,
                        "overall_score": state["overall_score"], "strict_score": state["strict_score"],
                        "objective_score": state.get("objective_score"),
                        "subjective_scores": "inherited from the pre-session baseline; not re-reviewed",
                        "scan_coverage": state.get("scan_coverage", {})}
            return output.read_bytes(), manifest
        finally:
            cleanup = subprocess.run(["git", "worktree", "remove", "--force", str(checkout)],
                                     cwd=directory, capture_output=True, text=True, timeout=30)
            if cleanup.returncode:
                raise RuntimeError("could not remove scorecard worktree")


def publish(repo: str, branch: str, directory: Path, baseline: Path) -> dict:
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo) or not branch.startswith("desloppify/"):
        raise ValueError("invalid repository or run branch")
    found = command(["gh", "pr", "list", "--repo", repo, "--state", "open",
                     "--limit", "1000", "--json", "number,headRefName"])
    if found.returncode:
        raise RuntimeError("could not discover this run's PRs")
    candidates = json.loads(found.stdout)
    if len(candidates) >= 1000:
        raise ValueError("PR discovery reached its limit; refusing a partial list")
    numbers = sorted({pr["number"] for pr in candidates
                      if pr["headRefName"] == branch or pr["headRefName"].startswith(branch + "-")})
    if not numbers:
        return {"status": "skipped", "reason": "no PRs"}
    if any(type(number) is not int or number <= 0 for number in numbers):
        raise ValueError("invalid PR number")
    prs = [api(repo, f"pulls/{number}") for number in numbers]
    if not all(eligible(pr, repo, branch) for pr in prs):
        raise ValueError("PR does not belong to this run in this repository")
    updated, snapshots, errors = [], [], []
    for pr in prs:
        number, source = pr["number"], pr["head"]["sha"]
        try:
            if not re.fullmatch(r"[0-9a-f]{40}", source):
                raise ValueError("invalid PR head SHA")
            git(directory, "cat-file", "-e", source + "^{commit}")
            image, manifest = scan_snapshot(directory, baseline, source)
            current = api(repo, f"pulls/{number}")
            if not eligible(current, repo, branch) or current["head"]["sha"] != source:
                raise ValueError("PR changed during scorecard scan")
            snapshot = publish_image(repo, image, manifest)
            url = f"https://github.com/{repo}/blob/{snapshot}/scorecard.png?raw=true"
            coverage = manifest["scan_coverage"].get("typescript", {})
            coverage_text = "full" if coverage.get("status") == "full" and not coverage.get("warnings") else "reduced or unreported; see provenance"
            section = (f"{START}\n### Desloppify scorecard\n\n"
                       f"![Desloppify scorecard]({url})\n\n"
                       f"Scanned PR head [{source[:12]}](https://github.com/{repo}/commit/{source}). "
                       "Mechanical results are from this commit. Subjective scores are inherited "
                       "from the pre-session review baseline, not a new review.\n\n"
                       f"Detector coverage: **{coverage_text}**.\n\n"
                       f"[Score provenance](https://github.com/{repo}/blob/{snapshot}/snapshot.json) "
                       "records the scan time, state hashes, and detector coverage.\n"
                       f"{END}")
            current = api(repo, f"pulls/{number}")
            if not eligible(current, repo, branch) or current["head"]["sha"] != source:
                raise ValueError("PR changed during scorecard publication")
            body = replace_section(current.get("body") or "", section)
            api(repo, f"pulls/{number}", {"body": body}, method="PATCH")
            updated.append(number)
            snapshots.append({"pr": number, "source_commit": source,
                              "snapshot_commit": snapshot, "url": url})
        except Exception as exc:
            errors.append(f"PR #{number}: {exc}")
    return {"status": "error" if errors else "published", "prs": updated,
            "snapshots": snapshots, "errors": errors}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    root_parser = parser
    sub = parser.add_subparsers(dest="action", required=True)
    capture = sub.add_parser("capture")
    capture.add_argument("--state-dir", type=Path, required=True)
    capture.add_argument("--baseline", type=Path, required=True)
    parser = sub.add_parser("publish")
    parser.add_argument("--repo", required=True)
    parser.add_argument("--run-branch", required=True)
    parser.add_argument("--dir", type=Path, required=True)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    args = root_parser.parse_args()
    if args.action == "capture":
        capture_baseline(args.state_dir, args.baseline)
        return 0
    global _deadline
    _deadline = time.monotonic() + 900
    report = json.loads(args.report.read_text())
    try:
        result = publish(args.repo, args.run_branch, args.dir, args.baseline)
    except Exception as exc:
        result = {"status": "error", "error": str(exc)}
    report["scorecard"] = result
    args.report.write_text(json.dumps(report, indent=2) + "\n")
    print("desloppify_scorecard " + json.dumps(result), file=sys.stderr)
    return 1 if result["status"] == "error" else 0


if __name__ == "__main__":
    raise SystemExit(main())
