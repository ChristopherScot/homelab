"""Before/after evidence for a change: the same scenario rendered on the base and on the change.

The agent writes, in the profile's evidence directory, a seed (a test the
project's runner executes) that creates the data its scenarios need and
writes the users it made, as {"name": id}, to the file the runner names in
$QUALITY_EVIDENCE_USERS; and scenarios.json naming the pages to show and as
whom:

    [{"name": "tutor-dashboard", "path": "/tutor", "user": "tutor",
      "viewports": [{"name": "desktop", "width": 1280, "height": 900}]}]

`judge` renders the base first, then the change, each from freshly reset
state seeded by its own code, each dev server on a port no other server
used. A page the change breaks, or a console error or failed request it adds
that a second render of the change repeats, refuses it; a visual difference
is shown, not judged. When the sides cannot be compared (a server that never
serves, a page that never loads, a capture that crashes or hangs)
the outcome is inconclusive: never a pass, never a refusal.
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import time
import urllib.error
import urllib.request
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, ContextManager

from procs import run_group

HERE = Path(__file__).parent
NODE_MODULES = os.environ.get("EVIDENCE_NODE_PATH", "/usr/local/lib/node_modules")
TYPICAL_S = 1200
SEED_TIMEOUT_S = 600
RESET_TIMEOUT_S = 600
SERVER_READY_TIMEOUT_S = 300
CAPTURE_TIMEOUT_S = 900
STOP_GRACE_S = 15
USERS_ENV = "QUALITY_EVIDENCE_USERS"
RUNNER_SECRETS = ("GH_TOKEN", "GITHUB_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY")
DEFAULT_VIEWPORTS = ({"name": "desktop", "width": 1280, "height": 900},
                     {"name": "mobile", "width": 390, "height": 844})
UI_SUFFIXES = (".tsx", ".jsx", ".css", ".scss")
WITHOUT_EVIDENCE = {"not_visible": "the agent states nothing a user sees changes",
                    "no_evidence": "nothing was rendered"}
MARKDOWN = re.compile(r"([\\`*_{}\[\]()#+\-.!<>|~])")
VARYING = ((re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I), "<uuid>"),
           (re.compile(r"(localhost|127\.0\.0\.1):\d+"), r"\1:<port>"),
           (re.compile(r"\b(?=[0-9a-f]*\d)[0-9a-f]{8,}\b"), "<hex>"),
           (re.compile(r"\b\d+(\.\d+)?\s?(ms|s)\b"), "<time>"),
           (re.compile(r"/\d+(?=[/?#\s]|$)"), "/N"),
           (re.compile(r"\d{4,}"), "N"))


class NoEvidence(Exception):
    """The agent's scenario cannot be rendered: its input, not the change or the pod, is at fault."""


class Inconclusive(Exception):
    """The two sides could not be compared, so the evidence says nothing either way."""


class NotVisible(Exception):
    """The agent judged that nothing a user sees changes; its reason goes in the PR for a reviewer to check."""


class SeedFailed(Exception):
    """The seed did not run, or did not record its users. `timed_out` says nothing about the seed itself."""

    def __init__(self, reason: str, timed_out: bool = False):
        super().__init__(reason)
        self.timed_out = timed_out

    def fault(self) -> Exception:
        """Whose fault a first seed's failure is: the scenario's, unless it ran out of time."""
        return Inconclusive(str(self)) if self.timed_out else NoEvidence(str(self))


@dataclass(frozen=True)
class EvidenceConfig:
    """The profile's `evidence` section: how this project seeds data and renders a page as a given user."""
    dir: str
    seed: str
    server: str
    act_as: dict
    env: dict = field(default_factory=dict)
    env_template: str = ""
    reset: tuple[str, ...] = ()
    hide: str = ""
    ignore_requests: tuple[str, ...] = ()
    agent_notes: str = ""

    @classmethod
    def from_profile(cls, data: dict | None) -> "EvidenceConfig | None":
        if not data:
            return None
        missing = {"dir", "seed", "server", "act_as"} - set(data)
        if missing:
            raise ValueError(f"evidence is missing {', '.join(sorted(missing))}")
        if not isinstance(data["act_as"], dict) or set(data["act_as"]) != {"env"}:
            raise ValueError('evidence.act_as must be {"env": "<variable the server reads the user id from>"}')
        return cls(dir=data["dir"].strip("/"), seed=data["seed"], server=data["server"],
                   act_as=dict(data["act_as"]), env=dict(data.get("env", {})),
                   env_template=data.get("env_template", ""), reset=tuple(data.get("reset", ())),
                   hide=", ".join(data.get("hide_selectors", ())),
                   ignore_requests=tuple(data.get("ignore_requests", ())), agent_notes=data.get("agent_notes", ""))

    def expand(self, command: str, port: int | None = None) -> str:
        """A profile command or value with its {dir} and, when given, {port} filled in."""
        command = command.replace("{dir}", self.dir)
        return command if port is None else command.replace("{port}", str(port))

    def seed_line(self) -> str:
        return self.expand(self.seed)

    def path(self, project: str) -> str:
        """The evidence directory, relative to the repository root."""
        return self.dir if project in ("", ".") else f"{project.strip('/')}/{self.dir}"

    def ignore_line(self, project: str) -> str:
        """The `.git/info/exclude` line that keeps this directory out of every commit."""
        return f"/{self.path(project)}/"


@dataclass
class Comparison:
    scenario: str
    viewport: str
    path: str
    id: str
    before: str | None = None
    after: str | None = None
    diff: str | None = None
    changed_ratio: float | None = None
    before_error: str | None = None
    after_error: str | None = None
    before_status: int | None = None
    after_status: int | None = None
    new_console_errors: list[str] = field(default_factory=list)
    new_failed_requests: list[str] = field(default_factory=list)

    @property
    def compared(self) -> bool:
        return self.before_error is None


@dataclass
class Outcome:
    """What the evidence says. status: "compared", "not_visible", "no_evidence", "inconclusive" or "not_applicable"."""
    status: str
    reason: str = ""
    problems: list[str] = field(default_factory=list)
    summary: dict | None = None

    def check(self) -> str:
        if self.status in WITHOUT_EVIDENCE:
            return f"no before/after evidence: {WITHOUT_EVIDENCE[self.status]}: {as_text(self.reason)}"
        if self.status != "compared":
            return f"no before/after evidence: {self.reason}"
        shots = (self.summary or {}).get("shots", [])
        compared = [s for s in shots if s["before_error"] is None]
        differ = sum(1 for s in compared if (s.get("changed_ratio") or 0) > 0)
        line = (f"before/after: {len(compared)} of {len(shots)} screenshot(s) compared, each side "
                f"seeded fresh; {differ} differ visibly")
        return line + ("" if self.problems else "; no new console errors or failed requests")


def as_text(text: str) -> str:
    """Text someone else wrote, safe to put in a PR: no markup, no links or images, no mentions."""
    return MARKDOWN.sub(r"\\\1", text).replace("@", "@\u200d")


def _longest_backtick_run(text: str) -> int:
    return max((len(run) for run in re.findall(r"`+", text)), default=0)


def as_code(text: str) -> str:
    """Text someone else wrote, on one line as inline code: nothing in it renders, nor mentions anyone."""
    text = " ".join(text.split())
    ticks = "`" * (_longest_backtick_run(text) + 1)
    pad = " " if text.startswith("`") or text.endswith("`") else ""
    return f"{ticks}{pad}{text}{pad}{ticks}"


def as_code_block(text: str, language: str) -> list[str]:
    """A file someone else wrote, as a code block its own backticks cannot close."""
    fence = "`" * max(3, _longest_backtick_run(text) + 1)
    return [f"{fence}{language}", text.rstrip(), fence]


def ui_files(project: str, changed: list[str]) -> list[str]:
    prefix = "" if project in ("", ".") else project.rstrip("/") + "/"
    return [p for p in changed if p.startswith(prefix) and p.endswith(UI_SUFFIXES)]


def scrubbed_env() -> dict[str, str]:
    """The runner's environment without its credentials: the seed and the app under test never need them."""
    return {k: v for k, v in os.environ.items() if k not in RUNNER_SECRETS}


def seed_command(config: EvidenceConfig, users_file: Path) -> list[str]:
    return ["env", *(f"-u{name}" for name in RUNNER_SECRETS), f"{USERS_ENV}={users_file}",
            "bash", "-c", config.seed_line()]


def _safe(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", text).strip("-.") or "x"


def load_scenarios(source: Path) -> list[dict]:
    """The agent's scenarios.json, checked and with every default filled in, so nothing downstream guesses."""
    try:
        raw = json.loads((source / "scenarios.json").read_text())
    except (OSError, ValueError) as exc:
        raise NoEvidence(f"cannot read scenarios.json: {exc}"[:300]) from exc
    if isinstance(raw, dict) and set(raw) == {"not_visible"}:
        reason = " ".join(raw["not_visible"].split())[:500] if isinstance(raw["not_visible"], str) else ""
        if not reason:
            raise NoEvidence('scenarios.json says "not_visible" without saying why')
        raise NotVisible(reason)
    if not isinstance(raw, list) or not raw:
        raise NoEvidence('scenarios.json must be a non-empty list, or {"not_visible": "<why>"}')
    scenarios, ids = [], set()
    for item in raw:
        if not isinstance(item, dict) or not all(isinstance(item.get(k), str) and item[k]
                                                 for k in ("name", "path", "user")):
            raise NoEvidence(f"every scenario needs a name, a path and a user: {json.dumps(item)[:200]}")
        if not item["path"].startswith("/"):
            raise NoEvidence(f"scenario {item['name']!r}: the path must start with /")
        viewports = item.get("viewports") or [dict(v) for v in DEFAULT_VIEWPORTS]
        if not isinstance(viewports, list) or not all(
                isinstance(v, dict) and isinstance(v.get("name"), str)
                and isinstance(v.get("width"), int) and isinstance(v.get("height"), int) for v in viewports):
            raise NoEvidence(f"scenario {item['name']!r}: each viewport needs a name, a width and a height")
        resolved = []
        for v in viewports:
            shot_id = f"{_safe(item['name'])}-{_safe(v['name'])}"
            if shot_id in ids:
                raise NoEvidence(f"two shots would share the name {shot_id!r}")
            ids.add(shot_id)
            resolved.append({"name": v["name"], "width": v["width"], "height": v["height"], "id": shot_id})
        scenarios.append({"name": item["name"], "path": item["path"], "user": item["user"],
                          "viewports": resolved})
    return scenarios


def _read_users(users_file: Path, wanted: set[str]) -> dict[str, str]:
    try:
        users = json.loads(users_file.read_text())
    except (OSError, ValueError) as exc:
        raise SeedFailed(f"the seed did not write its users to ${USERS_ENV}: {exc}"[:300]) from exc
    if not isinstance(users, dict) or not all(isinstance(v, (str, int)) for v in users.values()):
        raise SeedFailed(f'the seed must write its users as {{"name": id}}, not {str(users)[:100]}')
    missing = wanted - set(users)
    if missing:
        raise SeedFailed(f"the seed recorded no user {', '.join(sorted(missing))}")
    return {k: str(v) for k, v in users.items()}


def _normalise(message: str) -> str:
    for pattern, replacement in VARYING:
        message = pattern.sub(replacement, message)
    return message


def new_messages(before: list[str], after: list[str]) -> list[str]:
    """Messages the change adds: ones the base never logged, or logged less than half as often."""
    seen = Counter(_normalise(m) for m in before)
    grew = {k for k, n in Counter(_normalise(m) for m in after).items() if n > 2 * seen[k]}
    return sorted({m for m in after if _normalise(m) in grew})


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def accepting(port: int) -> bool:
    with contextlib.suppress(OSError), socket.create_connection(("127.0.0.1", port), timeout=1):
        return True
    return False


def server_env(config: EvidenceConfig, project_dir: Path, user_id: str, port: int) -> dict[str, str]:
    env = scrubbed_env()
    if config.env_template:
        template = project_dir / config.env_template
        if template.exists():
            for line in template.read_text().splitlines():
                key = line.split("=", 1)[0].strip()
                if re.fullmatch(r"[A-Z0-9_]+", key) and not env.get(key):
                    env[key] = "quality-placeholder"
    for key, value in config.env.items():
        env[key] = config.expand(str(value), port)
    env[config.act_as["env"]] = user_id
    return env


def _wait_until_serving(port: int, process: subprocess.Popen) -> None:
    end = time.monotonic() + SERVER_READY_TIMEOUT_S
    while time.monotonic() < end:
        if process.poll() is not None:
            raise Inconclusive(f"the dev server exited with {process.returncode} before serving")
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=10)
            return
        except urllib.error.HTTPError:
            return
        except (urllib.error.URLError, OSError):
            time.sleep(2)
    raise Inconclusive(f"the dev server was not serving after {SERVER_READY_TIMEOUT_S}s")


def stop(process: subprocess.Popen, port: int) -> None:
    """End the server's whole process group, and return only once nothing listens on its port."""
    with contextlib.suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGTERM)
    end = time.monotonic() + STOP_GRACE_S
    while time.monotonic() < end and accepting(port):
        time.sleep(0.5)
    with contextlib.suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGKILL)
    with contextlib.suppress(subprocess.TimeoutExpired):
        process.wait(timeout=STOP_GRACE_S)
    end = time.monotonic() + STOP_GRACE_S
    while time.monotonic() < end and accepting(port):
        time.sleep(0.5)
    if accepting(port):
        raise Inconclusive(f"something still listens on port {port} after its dev server was stopped")


def _log(log: Path, line: str) -> None:
    with log.open("a") as f:
        f.write(f"=== {line}\n")


def capture(config: EvidenceConfig, project_dir: Path, scenarios: list[dict], users: dict[str, str],
            out_dir: Path, log: Path) -> list[dict]:
    """Render every scenario on one tree, one dev server per user, each on a port no other server used."""
    results: list[dict] = []
    by_user: dict[str, list[dict]] = {}
    for scenario in scenarios:
        by_user.setdefault(scenario["user"], []).append(scenario)
    for user, theirs in by_user.items():
        user_dir = out_dir / _safe(user)
        user_dir.mkdir(parents=True, exist_ok=True)
        (user_dir / "scenarios.json").write_text(json.dumps({"hide": config.hide, "ignore": list(config.ignore_requests),
                                                             "scenarios": theirs}))
        port = free_port()
        with log.open("a") as log_file:
            log_file.write(f"\n=== {out_dir.name} as {user} on :{port}\n")
            log_file.flush()
            server = subprocess.Popen(["bash", "-c", config.expand(config.server, port)],
                                      cwd=project_dir, env=server_env(config, project_dir, users[user], port),
                                      stdout=log_file, stderr=subprocess.STDOUT, start_new_session=True)
        started = time.monotonic()
        try:
            _wait_until_serving(port, server)
            _log(log, f"{out_dir.name} as {user}: serving after {time.monotonic() - started:.0f}s")
            try:
                done = run_group(["node", str(HERE / "evidence" / "capture.cjs"), str(user_dir / "scenarios.json"),
                                  f"http://127.0.0.1:{port}", str(user_dir)],
                                 CAPTURE_TIMEOUT_S, env={**os.environ, "NODE_PATH": NODE_MODULES})
                if done.returncode != 0:
                    raise Inconclusive(f"the capture did not complete: {done.stderr.strip()[-250:]}")
                captured = json.loads((user_dir / "capture.json").read_text())
            except subprocess.TimeoutExpired as exc:
                raise Inconclusive("capturing the pages ran out of time") from exc
            except (OSError, ValueError) as exc:
                raise Inconclusive(f"the capture did not complete: {exc}"[:300]) from exc
            _log(log, f"{out_dir.name} as {user}: captured after {time.monotonic() - started:.0f}s")
        finally:
            stop(server, port)
        for item in captured:
            if item.get("screenshot"):
                item["screenshot"] = str(user_dir / item["screenshot"])
            results.append(item)
    return results


def compare(before: list[dict], after: list[dict], diff_dir: Path) -> list[Comparison]:
    """Pair the two sides' captures and say what the change did to each."""
    keyed = {b["id"]: b for b in before}
    found = []
    diff_dir.mkdir(parents=True, exist_ok=True)
    for a in after:
        b = keyed.get(a["id"])
        c = Comparison(scenario=a["scenario"], viewport=a["viewport"], path=a["path"], id=a["id"],
                       before=(b or {}).get("screenshot"), after=a.get("screenshot"),
                       before_error=b.get("error") if b else "no capture without the change",
                       after_error=a.get("error"),
                       before_status=(b or {}).get("status"), after_status=a.get("status"))
        if b:
            c.new_console_errors = new_messages(b.get("consoleErrors", []), a.get("consoleErrors", []))
            c.new_failed_requests = new_messages(b.get("failedRequests", []), a.get("failedRequests", []))
        if c.before and c.after:
            target = diff_dir / f"{a['id']}.png"
            with contextlib.suppress(ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
                out = run_group(["node", str(HERE / "evidence" / "diff.cjs"), c.before, c.after, str(target)],
                                300, env={**os.environ, "NODE_PATH": NODE_MODULES})
                if out.returncode == 0:
                    stats = json.loads(out.stdout)
                    c.changed_ratio = stats["changed"] / max(stats["total"], 1)
                    c.diff = str(target)
        found.append(c)
    return found


def _broken(status: int | None) -> bool:
    return status is not None and status >= 500


def problems(comparisons: list[Comparison]) -> list[str]:
    """What refuses the change, or raises Inconclusive when the comparisons cannot say.

    Only what the change side served counts against it: a page it breaks, or
    errors and failed requests it adds. A page that never loaded with the
    change, or no shot the base rendered, is Inconclusive."""
    if not any(c.compared for c in comparisons):
        raise Inconclusive("no scenario rendered without the change, so nothing could be compared")
    found = []
    for c in comparisons:
        if not c.compared:
            continue
        where = f"{c.scenario} ({c.viewport}, {c.path})"
        if c.after_error:
            raise Inconclusive(f"{where} did not load with the change: {c.after_error}")
        if _broken(c.after_status) and not _broken(c.before_status):
            found.append(f"{where} answers {c.after_status} with the change, {c.before_status} without it")
        if c.new_console_errors:
            found.append(f"{where} logs new console errors, e.g. {c.new_console_errors[0][:200]}")
        if c.new_failed_requests:
            found.append(f"{where} makes requests that fail only with the change, e.g. {c.new_failed_requests[0]}")
    return found


def _keep_repeated(comparisons: list[Comparison], again: list[Comparison]) -> None:
    """Keep only the new messages a second render of the change also shows; one-off noise refuses nothing."""
    other = {c.id: c for c in again}
    for c in comparisons:
        o = other.get(c.id)
        repeated_console = {_normalise(m) for m in (o.new_console_errors if o else [])}
        repeated_requests = {_normalise(m) for m in (o.new_failed_requests if o else [])}
        c.new_console_errors = [m for m in c.new_console_errors if _normalise(m) in repeated_console]
        c.new_failed_requests = [m for m in c.new_failed_requests if _normalise(m) in repeated_requests]


def committed(files: list[str], project: str, config: EvidenceConfig) -> list[str]:
    """Changed files that are the agent's evidence, which must never reach the PR."""
    prefix = config.ignore_line(project).lstrip("/")
    return [f for f in files if f.startswith(prefix)]


def stash(project_dir: Path, config: EvidenceConfig, keep: Path) -> bool:
    """Move the agent's evidence out of the tree, so no check sees it and no commit can carry it."""
    shutil.rmtree(keep, ignore_errors=True)
    source = project_dir / config.dir
    if not source.is_dir():
        return False
    shutil.move(str(source), str(keep))
    return True


def clear(project_dir: Path, config: EvidenceConfig) -> None:
    """Remove the evidence from a reused clone; git clean leaves it, because it is ignored."""
    shutil.rmtree(project_dir / config.dir, ignore_errors=True)


@contextlib.contextmanager
def _placed(source: Path, project_dir: Path, config: EvidenceConfig):
    target = project_dir / config.dir
    shutil.rmtree(target, ignore_errors=True)
    shutil.copytree(source, target)
    try:
        yield target
    finally:
        shutil.rmtree(target, ignore_errors=True)


def _reset(config: EvidenceConfig, project_dir: Path) -> None:
    for command in config.reset:
        try:
            done = run_group(["bash", "-c", config.expand(command)], RESET_TIMEOUT_S, cwd=project_dir,
                             env=scrubbed_env())
        except subprocess.TimeoutExpired as exc:
            raise Inconclusive(f"resetting state with `{command}` timed out") from exc
        if done.returncode != 0:
            tail = " | ".join((done.stdout + done.stderr).strip().splitlines()[-4:])
            raise Inconclusive(f"resetting state with `{command}` failed: {tail}"[:400])


def _seed(config: EvidenceConfig, seed_dir: Path, users_file: Path, wanted: set[str], log: Path) -> dict[str, str]:
    """Reset shared state, run the seed in `seed_dir`, and return the users it wrote."""
    started = time.monotonic()
    _reset(config, seed_dir)
    _log(log, f"{users_file.stem}: reset in {time.monotonic() - started:.0f}s")
    started = time.monotonic()
    users_file.unlink(missing_ok=True)
    try:
        seeded = run_group(seed_command(config, users_file), SEED_TIMEOUT_S, cwd=seed_dir)
    except subprocess.TimeoutExpired as exc:
        raise SeedFailed("the seed timed out", timed_out=True) from exc
    if seeded.returncode != 0:
        tail = " | ".join((seeded.stdout + seeded.stderr).strip().splitlines()[-4:])
        raise SeedFailed(f"the seed failed: {tail}"[:400])
    _log(log, f"{users_file.stem}: seeded in {time.monotonic() - started:.0f}s")
    return _read_users(users_file, wanted)


def preview(project_dir: Path, config: EvidenceConfig, out: Path) -> list[dict]:
    """Seed and render the scenarios on the change alone, so the agent can look before the gate does."""
    scenarios = load_scenarios(project_dir / config.dir)
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir(parents=True)
    try:
        users = _seed(config, project_dir, out / "users.json", {s["user"] for s in scenarios}, out / "servers.log")
    except SeedFailed as exc:
        raise exc.fault() from exc
    return capture(config, project_dir, scenarios, users, out / "change", out / "servers.log")


def judge(source: Path, change_dir: Path, base_dir: Callable[[], ContextManager[Path]],
          config: EvidenceConfig, out: Path, ui: list[str]) -> Outcome:
    """Render the scenarios without and with the change, and say what the change did.

    `source` is the agent's evidence, already out of the tree, or absent;
    `base_dir` opens the project directory in a checkout of the base."""
    if not ui and not source.is_dir():
        return Outcome("not_applicable")
    try:
        return _judge(source, change_dir, base_dir, config, out, ui)
    except NotVisible as exc:
        return Outcome("not_visible", str(exc), summary={"status": "not_visible", "reason": str(exc), "ui": ui})
    except NoEvidence as exc:
        return Outcome("no_evidence", str(exc), summary={"status": "no_evidence", "reason": str(exc), "ui": ui})
    except Inconclusive as exc:
        return Outcome("inconclusive", str(exc))


def _judge(source: Path, change_dir: Path, base_dir: Callable[[], ContextManager[Path]],
           config: EvidenceConfig, out: Path, ui: list[str]) -> Outcome:
    if not source.is_dir():
        raise NoEvidence("the change touches UI files and no scenarios were written")
    scenarios = load_scenarios(source)
    wanted = {s["user"] for s in scenarios}
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir(parents=True)
    log = out / "servers.log"

    def seeded(tree: Path, name: str) -> dict[str, str]:
        """A seed that already ran once failing later cannot be pinned on the scenario: inconclusive."""
        try:
            return _seed(config, tree, out / f"users-{name}.json", wanted, log)
        except SeedFailed as exc:
            raise Inconclusive(f"{exc} on the {name} render, after it had run") from exc

    def render_change(name: str) -> list[dict]:
        with _placed(source, change_dir, config):
            return capture(config, change_dir, scenarios, seeded(change_dir, name), out / name, log)

    fallback = None
    with base_dir() as base, _placed(source, base, config):
        try:
            users = _seed(config, base, out / "users-before.json", wanted, log)
        except SeedFailed as exc:
            if exc.timed_out:
                raise exc.fault() from exc
            with _placed(source, change_dir, config):
                try:
                    users = _seed(config, change_dir, out / "users-before.json", wanted, log)
                except SeedFailed as again:
                    raise again.fault() from again
            fallback = (f"the seed does not run without the change ({exc}), so the change's code seeded "
                        "the side without it; console errors and failed requests are not compared")
        before = capture(config, base, scenarios, users, out / "before", log)

    comparisons = compare(before, render_change("after"), out / "diff")
    if fallback:
        for c in comparisons:
            c.new_console_errors, c.new_failed_requests = [], []
        if any(a.get("consoleErrors") or a.get("failedRequests") for a in before):
            raise Inconclusive("the side without the change was seeded by the change's code and logged errors, "
                               "so which errors are the change's cannot be told")
    found = problems(comparisons)
    if any(c.new_console_errors or c.new_failed_requests for c in comparisons):
        _keep_repeated(comparisons, compare(before, render_change("after-again"), out / "diff-again"))
        found = problems(comparisons)
    summary = {"status": "compared", "shots": [dataclasses.asdict(c) for c in comparisons], "ui": ui,
               "notes": [fallback] if fallback else [],
               "files": {p.name: p.read_text(errors="replace")[:6000] for p in sorted(source.iterdir())
                         if p.is_file() and p.suffix in (".ts", ".tsx", ".json") and p.name != "users.json"}}
    return Outcome("compared", problems=found, summary=summary)


def asset_name(pr: int | str, shot: dict, kind: str) -> str:
    return f"pr-{pr}-{shot['id']}-{kind}.png"


def assets(summary: dict | None, pr: int | str) -> list[tuple[str, str]]:
    """(local file, release asset name) for every image a PR shows."""
    out = []
    for shot in (summary or {}).get("shots", []):
        for kind in ("before", "after", "diff"):
            if shot.get(kind):
                out.append((shot[kind], asset_name(pr, shot, kind)))
    return out


def render_testing(summary: dict, pr: int | str | None, repo: str, uploaded: set[str] | None = None) -> str:
    """The PR's Testing section: what was rendered against what the change touched, and the images."""
    lines = []
    if summary.get("status") in WITHOUT_EVIDENCE:
        lines += [f"**Unverified UI change**: {WITHOUT_EVIDENCE[summary['status']]}:", "",
                  "> " + as_text(str(summary.get("reason", "")))]
    if summary.get("ui"):
        ui = summary["ui"]
        paths = sorted({s["path"] for s in summary.get("shots", [])})
        lines += ["", f"UI files changed: {', '.join(as_code(u) for u in ui[:20])}"
                  + (f" and {len(ui) - 20} more" if len(ui) > 20 else ""),
                  f"Pages rendered: {', '.join(as_code(p) for p in paths) or 'none'}", ""]
    lines += [f"- {as_text(note)}" for note in summary.get("notes", [])]
    url = f"https://github.com/{repo}/releases/download/pr-assets/"

    def cell(shot: dict, kind: str) -> str:
        name = asset_name(pr, shot, kind) if pr else ""
        if shot.get(kind) and pr and (uploaded is None or name in uploaded):
            return f"![{kind}]({url}{name})"
        return "—"

    for shot in summary.get("shots", []):
        title = f"**{as_text(shot['scenario'])}** · {as_text(shot['viewport'])} · {as_code(shot['path'])}"
        if shot.get("changed_ratio") is not None:
            title += f" · {shot['changed_ratio']:.2%} of pixels differ"
        lines.append(title)
        if shot.get("before_error"):
            lines.append(f"- not compared: without the change, {as_text(shot['before_error'])}")
        lines += ["", "| Before | After | Diff |", "|---|---|---|",
                  "| " + " | ".join(cell(shot, k) for k in ("before", "after", "diff")) + " |", ""]
        for label, items in (("New console errors", shot.get("new_console_errors")),
                             ("Requests failing only with the change", shot.get("new_failed_requests"))):
            if items:
                lines.append(f"{label}:")
                lines += [f"- {as_code(i[:200])}" for i in items[:10]]
                lines.append("")
    files = summary.get("files", {})
    if files:
        lines += ["<details><summary>The scenario: what the seed created and what was shown</summary>", ""]
        for name, text in files.items():
            language = "ts" if name.endswith((".ts", ".tsx")) else "json"
            lines += [as_code(name), "", *as_code_block(text, language), ""]
        lines.append("</details>")
    return "\n".join(lines).strip()
