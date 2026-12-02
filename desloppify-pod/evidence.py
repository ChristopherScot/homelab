"""Before/after evidence for a change: the same scenario rendered on the base and on the change.

The agent writes, in the profile's evidence directory, a seed (a test the
project's runner executes) that creates the data its scenarios need and
records the users it made in users.json, and scenarios.json naming the pages
to show and as whom:

    [{"name": "tutor-dashboard", "path": "/tutor", "user": "tutor",
      "viewports": [{"name": "desktop", "width": 1280, "height": 900}]}]

The runner seeds once, then for each side starts the project's dev server as
each user in turn, captures that user's scenarios, and compares: a console
error or failed request the change adds refuses it; a visual difference is
shown, not judged.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).parent
NODE_MODULES = os.environ.get("EVIDENCE_NODE_PATH", "/usr/local/lib/node_modules")
SERVER_READY_TIMEOUT_S = 600
CAPTURE_TIMEOUT_S = 1800
NUMBER = re.compile(r"\d+")
RUNNER_SECRETS = ("GH_TOKEN", "GITHUB_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY")


def scrubbed_env() -> dict[str, str]:
    """The runner's environment without its credentials: the seed and the app under test never need them."""
    return {k: v for k, v in os.environ.items() if k not in RUNNER_SECRETS}


def seed_command(config: "EvidenceConfig") -> list[str]:
    return ["env", *(f"-u{name}" for name in RUNNER_SECRETS), "bash", "-c", config.seed]


@dataclass(frozen=True)
class EvidenceConfig:
    """The profile's `evidence` section: how this project renders a page as a given user."""
    dir: str
    seed: str
    server: str
    port: int
    user_env: str
    env: dict = field(default_factory=dict)
    env_template: str = ""
    agent_notes: str = ""

    @classmethod
    def from_profile(cls, data: dict | None) -> "EvidenceConfig | None":
        if not data:
            return None
        missing = {"dir", "seed", "server", "port", "user_env"} - set(data)
        if missing:
            raise ValueError(f"evidence is missing {', '.join(sorted(missing))}")
        return cls(dir=data["dir"], seed=data["seed"], server=data["server"], port=int(data["port"]),
                   user_env=data["user_env"], env=dict(data.get("env", {})),
                   env_template=data.get("env_template", ""), agent_notes=data.get("agent_notes", ""))


@dataclass
class Shot:
    scenario: str
    viewport: str
    path: str
    before: str | None = None
    after: str | None = None
    diff: str | None = None
    changed_ratio: float | None = None
    before_error: str | None = None
    after_error: str | None = None
    new_console_errors: list[str] = field(default_factory=list)
    new_failed_requests: list[str] = field(default_factory=list)


def _normalise(message: str) -> str:
    return NUMBER.sub("N", message)


def new_messages(before: list[str], after: list[str]) -> list[str]:
    """Messages the change adds, ignoring numbers (ports, ids, timings) that differ between runs."""
    seen = {_normalise(m) for m in before}
    return sorted({m for m in after if _normalise(m) not in seen})


def server_env(config: EvidenceConfig, project_dir: Path, user_id: int | str) -> dict[str, str]:
    env = scrubbed_env()
    if config.env_template:
        template = project_dir / config.env_template
        if template.exists():
            for line in template.read_text().splitlines():
                key = line.split("=", 1)[0].strip()
                if re.fullmatch(r"[A-Z0-9_]+", key) and not env.get(key):
                    env[key] = "quality-placeholder"
    for key, value in config.env.items():
        env[key] = str(value).replace("{port}", str(config.port))
    env[config.user_env] = str(user_id)
    return env


def _wait_until_serving(port: int, process: subprocess.Popen) -> None:
    deadline = time.monotonic() + SERVER_READY_TIMEOUT_S
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"the dev server exited with {process.returncode} before serving")
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=10)
            return
        except urllib.error.HTTPError:
            return
        except (urllib.error.URLError, OSError):
            time.sleep(2)
    raise RuntimeError(f"the dev server was not serving after {SERVER_READY_TIMEOUT_S}s")


def _stop(process: subprocess.Popen) -> None:
    try:
        os.killpg(process.pid, signal.SIGTERM)
        process.wait(timeout=30)
    except (ProcessLookupError, subprocess.TimeoutExpired):
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def capture_side(config: EvidenceConfig, project_dir: Path, scenarios: list[dict],
                 users: dict, out_dir: Path, log: Path) -> list[dict]:
    """Render every scenario on one side, one dev server per user."""
    results: list[dict] = []
    by_user: dict[str, list[dict]] = {}
    for scenario in scenarios:
        by_user.setdefault(scenario["user"], []).append(scenario)
    for user, theirs in by_user.items():
        if user not in users:
            results += [{"scenario": s["name"], "viewport": v.get("name", "default"), "path": s["path"],
                         "error": f"the seed recorded no user {user!r}", "screenshot": None,
                         "consoleErrors": [], "failedRequests": []}
                        for s in theirs for v in (s.get("viewports") or [{}])]
            continue
        user_dir = out_dir / user
        user_dir.mkdir(parents=True, exist_ok=True)
        (user_dir / "scenarios.json").write_text(json.dumps(theirs))
        with log.open("a") as log_file:
            server = subprocess.Popen(["bash", "-c", config.server.replace("{port}", str(config.port))],
                                      cwd=project_dir, env=server_env(config, project_dir, users[user]),
                                      stdout=log_file, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            _wait_until_serving(config.port, server)
            subprocess.run(["node", str(HERE / "evidence" / "capture.cjs"), str(user_dir / "scenarios.json"),
                            f"http://127.0.0.1:{config.port}", str(user_dir)],
                           env={**os.environ, "NODE_PATH": NODE_MODULES}, timeout=CAPTURE_TIMEOUT_S,
                           check=True, capture_output=True)
            for item in json.loads((user_dir / "capture.json").read_text()):
                if item.get("screenshot"):
                    item["screenshot"] = str(Path(user) / item["screenshot"])
                results.append(item)
        except (RuntimeError, subprocess.SubprocessError, OSError, ValueError) as exc:
            results += [{"scenario": s["name"], "viewport": v.get("name", "default"), "path": s["path"],
                         "error": f"{type(exc).__name__}: {exc}"[:300], "screenshot": None,
                         "consoleErrors": [], "failedRequests": []}
                        for s in theirs for v in (s.get("viewports") or [{"name": "desktop"}, {"name": "mobile"}])]
        finally:
            _stop(server)
    return results


def compare(before: list[dict], after: list[dict], before_dir: Path, after_dir: Path,
            diff_dir: Path) -> list[Shot]:
    """Pair the two sides' captures and say what the change did to each."""
    keyed = {(b["scenario"], b["viewport"]): b for b in before}
    shots = []
    diff_dir.mkdir(parents=True, exist_ok=True)
    for a in after:
        b = keyed.get((a["scenario"], a["viewport"]), {})
        shot = Shot(scenario=a["scenario"], viewport=a["viewport"], path=a.get("path", ""),
                    before_error=b.get("error") if b else "no capture without the change",
                    after_error=a.get("error"),
                    new_console_errors=new_messages(b.get("consoleErrors", []), a.get("consoleErrors", [])),
                    new_failed_requests=new_messages(b.get("failedRequests", []), a.get("failedRequests", [])))
        if b.get("screenshot"):
            shot.before = str(before_dir / b["screenshot"])
        if a.get("screenshot"):
            shot.after = str(after_dir / a["screenshot"])
        if shot.before and shot.after:
            target = diff_dir / f"{a['scenario']}-{a['viewport']}.png"
            out = subprocess.run(["node", str(HERE / "evidence" / "diff.cjs"), shot.before, shot.after, str(target)],
                                 env={**os.environ, "NODE_PATH": NODE_MODULES}, capture_output=True, text=True,
                                 timeout=300)
            if out.returncode == 0:
                stats = json.loads(out.stdout)
                shot.diff = str(target)
                shot.changed_ratio = stats["changed"] / max(stats["total"], 1)
        shots.append(shot)
    return shots


def problems(shots: list[Shot]) -> list[str]:
    """What refuses the change: the page breaking, or errors and failed requests it adds."""
    found = []
    for s in shots:
        where = f"{s.scenario} ({s.viewport}, {s.path})"
        if s.after_error and not s.before_error:
            found.append(f"{where} renders without the change but not with it: {s.after_error}")
        if s.new_console_errors:
            found.append(f"{where} logs new console errors, e.g. {s.new_console_errors[0][:200]}")
        if s.new_failed_requests:
            found.append(f"{where} makes requests that fail only with the change, e.g. {s.new_failed_requests[0]}")
    return found


def committed(files: list[str], project: str, config: EvidenceConfig) -> list[str]:
    """Changed files that are the agent's evidence, which must never reach the PR."""
    root = config.dir.strip("/") + "/"
    prefix = "" if project in ("", ".") else project.strip("/") + "/"
    return [f for f in files if f.startswith(prefix + root)]


def stash(project_dir: Path, config: EvidenceConfig, keep: Path) -> bool:
    """Move the agent's evidence out of the tree, so no check sees it and no commit can carry it."""
    source = project_dir / config.dir
    if not source.is_dir():
        return False
    shutil.rmtree(keep, ignore_errors=True)
    shutil.move(str(source), str(keep))
    return True


def place(keep: Path, project_dir: Path, config: EvidenceConfig) -> Path:
    target = project_dir / config.dir
    shutil.rmtree(target, ignore_errors=True)
    shutil.copytree(keep, target)
    return target


def asset_name(pr: int | str, shot: dict, kind: str) -> str:
    stem = re.sub(r"[^A-Za-z0-9._-]+", "-", f"{shot['scenario']}-{shot['viewport']}").strip("-")
    return f"pr-{pr}-{stem}-{kind}.png"


def assets(summary: dict | None, pr: int | str) -> list[tuple[str, str]]:
    """(local file, release asset name) for every image a PR shows."""
    out = []
    for shot in (summary or {}).get("shots", []):
        for kind in ("before", "after", "diff"):
            if shot.get(kind):
                out.append((shot[kind], asset_name(pr, shot, kind)))
    return out


def render_testing(summary: dict | None, checks: list[str], pr: int | str | None, repo: str) -> str:
    """The PR's Testing section: before, after and diff for each scenario, and what the seed made."""
    if not summary:
        missing = [c for c in checks if c.startswith("no before/after evidence")]
        return "\n".join(f"- {c}" for c in missing) or "No before/after evidence for this change."
    url = f"https://github.com/{repo}/releases/download/pr-assets/"
    lines = []
    for shot in summary.get("shots", []):
        title = f"**{shot['scenario']}** · {shot['viewport']} · `{shot['path']}`"
        if shot.get("changed_ratio") is not None:
            title += f" · {shot['changed_ratio']:.2%} of pixels differ"
        lines.append(title)
        if shot.get("after_error") or shot.get("before_error"):
            lines.append(f"- without the change: {shot.get('before_error') or 'rendered'}; "
                         f"with it: {shot.get('after_error') or 'rendered'}")
        cells = [f"![{kind}]({url}{asset_name(pr, shot, kind)})" if shot.get(kind) and pr else "—"
                 for kind in ("before", "after", "diff")]
        lines += ["", "| Before | After | Diff |", "|---|---|---|", "| " + " | ".join(cells) + " |", ""]
        for label, items in (("New console errors", shot.get("new_console_errors")),
                             ("Requests failing only with the change", shot.get("new_failed_requests"))):
            if items:
                lines.append(f"{label}:")
                lines += [f"- `{i[:200]}`" for i in items[:10]]
                lines.append("")
    files = summary.get("files", {})
    if files:
        lines.append("<details><summary>The scenario: what the seed created and what was shown</summary>")
        lines.append("")
        for name, text in files.items():
            fence = "ts" if name.endswith((".ts", ".tsx")) else "json"
            lines += [f"`{name}`", "", f"```{fence}", text.rstrip(), "```", ""]
        lines.append("</details>")
    return "\n".join(lines)
