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
import fnmatch
import hashlib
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

import prompts
from procs import RUNNER_SECRETS, run_group, scrubbed_env
from untrusted import as_code, as_code_block, as_text

HERE = Path(__file__).parent
NODE_MODULES = os.environ.get("EVIDENCE_NODE_PATH", "/usr/local/lib/node_modules")
SEED_TIMEOUT_S = 600
RESET_TIMEOUT_S = 600
SERVER_READY_TIMEOUT_S = 300
CAPTURE_TIMEOUT_S = 900
STOP_GRACE_S = 15
USERS_ENV = "QUALITY_EVIDENCE_USERS"
DEFAULT_VIEWPORTS = ({"name": "desktop", "width": 1280, "height": 900},
                     {"name": "mobile", "width": 390, "height": 844})
PREVIEW_ENV = "QUALITY_EVIDENCE_PREVIEW"
VISIBLE_CHANGE = 0.001
SAW_CHARS = 500
COMPONENTS = (".tsx", ".jsx")
STYLESHEETS = (".css", ".scss")
UI_SUFFIXES = COMPONENTS + STYLESHEETS
VARYING = ((re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I), "<uuid>"),
           (re.compile(r"(localhost|127\.0\.0\.1):\d+"), r"\1:<port>"),
           (re.compile(r"\b(?=[0-9a-f]*\d)[0-9a-f]{8,}\b"), "<hex>"),
           (re.compile(r"\b\d+(\.\d+)?\s?(ms|s)\b"), "<time>"),
           (re.compile(r"/\d+(?=[/?#\s]|$)"), "/N"),
           (re.compile(r"\d{4,}"), "N"))
Varying = tuple[tuple[re.Pattern, str], ...]


class NoEvidence(Exception):
    """The agent's scenario cannot be rendered: its input, not the change or the pod, is at fault."""


class Inconclusive(Exception):
    """The two sides could not be compared, so the evidence says nothing either way."""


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
    render_when_deleted: tuple[str, ...] = ()
    varying_messages: "Varying" = ()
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
                   ignore_requests=tuple(data.get("ignore_requests", ())),
                   render_when_deleted=tuple(data.get("render_when_deleted", ())),
                   varying_messages=_varying(data.get("varying_messages", ())),
                   agent_notes=data.get("agent_notes", ""))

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
    """What the evidence says. status: "compared", "no_evidence", "inconclusive" or "not_applicable"."""
    status: str
    reason: str = ""
    problems: list[str] = field(default_factory=list)
    summary: dict | None = None

    def check(self) -> str:
        if self.status != "compared":
            return f"no before/after evidence: {as_text(self.reason)}"
        shots = (self.summary or {}).get("shots", [])
        compared = [s for s in shots if s["before_error"] is None]
        differ = sum(1 for s in compared if (s.get("changed_ratio") or 0) > 0)
        line = (f"before/after: {len(compared)} of {len(shots)} screenshot(s) compared, each side "
                f"seeded fresh; {differ} differ visibly")
        return line + ("" if self.problems else "; no new console errors or failed requests")


def ui_files(repo: Path, project: str, changed: list[str], config: EvidenceConfig) -> list[str]:
    """The UI files whose change a render can show. A deleted component has nothing left to render;
    a deleted stylesheet, or a file the profile names in render_when_deleted (a route, say), changes
    what the pages that had it look like. Those are fnmatch globs relative to the project, so `*`
    also matches across directories: `src/pages/*.tsx` covers `src/pages/admin/users.tsx`."""
    prefix = "" if project in ("", ".") else project.rstrip("/") + "/"

    def shown(path: str) -> bool:
        return ((repo / path).exists() or path.endswith(STYLESHEETS)
                or any(fnmatch.fnmatch(path[len(prefix):], g) for g in config.render_when_deleted))
    return [p for p in changed if p.startswith(prefix) and p.endswith(UI_SUFFIXES) and shown(p)]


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
    if not isinstance(raw, list) or not raw:
        raise NoEvidence("scenarios.json must be a non-empty list: every UI change is rendered")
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


def _varying(entries) -> "Varying":
    """The profile's `varying_messages`: parts of this app's messages that differ between renders of the same page."""
    parsed = []
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("pattern"), str) \
                or not isinstance(entry.get("as"), str) or not entry.get("why"):
            raise ValueError('evidence.varying_messages entries must be {"pattern": ..., "as": ..., "why": ...}')
        try:
            parsed.append((re.compile(entry["pattern"]), entry["as"]))
        except re.error as exc:
            raise ValueError(f"evidence.varying_messages: bad pattern {entry['pattern']!r}: {exc}") from exc
    return tuple(parsed)


def _normalise(message: str, varying: "Varying") -> str:
    for pattern, replacement in (*varying, *VARYING):
        message = pattern.sub(replacement, message)
    return message


def new_messages(before: list[str], after: list[str], varying: "Varying") -> list[str]:
    """Messages the change adds: ones the base never logged, or logged less than half as often.
    `varying` is the app's own noise, applied before the general kinds every app has."""
    seen = Counter(_normalise(m, varying) for m in before)
    grew = {k for k, n in Counter(_normalise(m, varying) for m in after).items() if n > 2 * seen[k]}
    return sorted({m for m in after if _normalise(m, varying) in grew})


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


def compare(before: list[dict], after: list[dict], diff_dir: Path, varying: "Varying") -> list[Comparison]:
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
            c.new_console_errors = new_messages(b.get("consoleErrors", []), a.get("consoleErrors", []), varying)
            c.new_failed_requests = new_messages(b.get("failedRequests", []), a.get("failedRequests", []), varying)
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


def _keep_repeated(comparisons: list[Comparison], again: list[Comparison], varying: "Varying") -> None:
    """Keep only the new messages a second render of the change also shows; one-off noise refuses nothing."""
    other = {c.id: c for c in again}
    for c in comparisons:
        o = other.get(c.id)
        repeated_console = {_normalise(m, varying) for m in (o.new_console_errors if o else [])}
        repeated_requests = {_normalise(m, varying) for m in (o.new_failed_requests if o else [])}
        c.new_console_errors = [m for m in c.new_console_errors if _normalise(m, varying) in repeated_console]
        c.new_failed_requests = [m for m in c.new_failed_requests if _normalise(m, varying) in repeated_requests]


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


def preview(project_dir: Path, base_project_dir: Path, config: EvidenceConfig, out: Path,
            version: str) -> Outcome:
    """Render the agent's scenarios without its change and with it, as the gate will, so it can look first.

    Writes the manifest the gate reads back: which version of the change was rendered and, for each
    shot, the before, after and diff images the agent is to open and how much of the page changed."""
    agent_dir = project_dir / config.dir
    kept = out.with_name(out.name + "-agent")
    if kept.is_dir() and not agent_dir.is_dir():
        _restore(kept, agent_dir)
    shutil.rmtree(kept, ignore_errors=True)
    if not agent_dir.is_dir():
        raise NoEvidence(f"there is no {config.dir} with a seed and scenarios to render")
    shutil.copytree(agent_dir, kept)

    @contextlib.contextmanager
    def base():
        yield base_project_dir

    try:
        outcome = judge(kept, project_dir, base, config, out, [])
    finally:
        _restore(kept, agent_dir)
    if outcome.summary:
        Manifest(version, {shot["id"]: {**{kind: shot[kind] for kind in ("before", "after", "diff") if shot.get(kind)},
                                        "changed_ratio": shot.get("changed_ratio")}
                           for shot in outcome.summary["shots"]}).write(out)
    return outcome


def _restore(kept: Path, agent_dir: Path) -> None:
    shutil.rmtree(agent_dir, ignore_errors=True)
    shutil.copytree(kept, agent_dir)
    shutil.rmtree(kept)


@dataclass
class Manifest:
    """What the agent's preview rendered: the version of the change, and each shot's images and diff."""
    version: str
    shots: dict[str, dict]

    FILE = "shots.json"

    def write(self, out: Path) -> None:
        (out / self.FILE).write_text(json.dumps(dataclasses.asdict(self), indent=2))

    @classmethod
    def read(cls, out: Path) -> Manifest | None:
        try:
            data = json.loads((out / cls.FILE).read_text())
            return cls(str(data["version"]), dict(data["shots"]))
        except (OSError, ValueError, KeyError, TypeError):
            return None


def describe_preview(outcome: Outcome) -> str:
    """What the preview tells the agent: each page's images to open, and what the gate would refuse."""
    blocks = []
    for shot in outcome.summary["shots"]:
        lines = [f"{shot['id']}: {shot['path']} ({shot['viewport']})"]
        if shot.get("before_error"):
            lines.append(f"  not compared: without the change, {shot['before_error']}")
        if shot.get("changed_ratio") is not None:
            lines.append(f"  {shot['changed_ratio']:.2%} of pixels differ"
                         + ("" if visibly_changed(shot["changed_ratio"]) else " (no visible change)"))
        lines += [f"  {kind}: {shot[kind]}" for kind in ("before", "after", "diff") if shot.get(kind)]
        lines += [f"  new console error: {e}" for e in shot.get("new_console_errors") or []]
        lines += [f"  request failing only with the change: {r}" for r in shot.get("new_failed_requests") or []]
        blocks.append("\n".join(lines))
    refused = "\n".join(f"- {problem}" for problem in outcome.problems) or "- nothing"
    return prompts.render("evidence-preview", shots="\n\n".join(blocks), refused=refused)


def visibly_changed(ratio: float | None) -> bool:
    """Whether a page changed by more than rendering noise."""
    return (ratio or 0) > VISIBLE_CHANGE


def digest(evidence_dir: Path) -> str:
    """A fingerprint of the agent's seed and scenarios, which git does not see."""
    h = hashlib.sha256()
    for path in sorted(p for p in evidence_dir.rglob("*") if p.is_file()):
        h.update(path.relative_to(evidence_dir).as_posix().encode() + b"\0" + path.read_bytes() + b"\0")
    return h.hexdigest()


def version(tree: str, evidence_dir: Path) -> str:
    """Which version of the change a render shows: the git tree of the code, and the seed and scenarios."""
    return f"{tree}+{digest(evidence_dir)}"


def screens_from(report: dict | None) -> list[dict]:
    """What the agent's report says it saw on each page."""
    screens = ((report or {}).get("output") or {}).get("screens")
    return [s for s in screens if isinstance(s, dict)] if isinstance(screens, list) else []


def attach_screens(summary: dict, screens: list[dict] | None) -> None:
    """Put what the agent says it saw on each page beside that page's images in the PR."""
    said = {s.get("shot"): s.get("saw") for s in screens or [] if isinstance(s, dict)}
    for shot in summary["shots"]:
        if isinstance(said.get(shot["id"]), str):
            shot["saw"] = said[shot["id"]]


def screens_problems(shots: list[dict], screens: list[dict] | None, opened: set[str],
                     manifest: Manifest | None, version: str) -> list[str]:
    """Why the agent cannot be said to have looked at the change it committed: no preview of that
    version, an image of a compared page it never opened, a page it said nothing about, or a
    "changed" that the diff it was shown contradicts."""
    if manifest is None:
        return ["the agent never rendered its pages with quality-evidence-preview, so it never saw them"]
    if manifest.version != version:
        return ["the agent's last preview rendered a different version of the change than the one it "
                "committed, so it never saw what it committed"]
    seen = {os.path.realpath(path) for path in opened}
    said = {s.get("shot"): s for s in screens or [] if isinstance(s, dict)}
    found = []
    for shot in shots:
        if shot.get("before_error") is not None:
            continue
        where = f"{shot['scenario']} ({shot['viewport']}, {shot['path']})"
        previewed = manifest.shots.get(shot["id"])
        if not previewed:
            found.append(f"{where}: the agent never previewed this page")
            continue
        unopened = [kind for kind in ("before", "after", "diff")
                    if previewed.get(kind) and os.path.realpath(previewed[kind]) not in seen]
        if unopened:
            found.append(f"{where}: the agent never opened its {', '.join(unopened)} image")
        claim = said.get(shot["id"])
        if not isinstance(claim, dict) or not isinstance(claim.get("changed"), bool) or not claim.get("saw"):
            found.append(f"{where}: the agent did not say whether it changed and what it saw")
        elif claim["changed"] != visibly_changed(previewed.get("changed_ratio")):
            found.append(f"{where}: the agent says the page {'changed' if claim['changed'] else 'did not change'}, "
                         f"but {(previewed.get('changed_ratio') or 0):.2%} of its pixels differed in the diff "
                         "it was shown")
    return found


def judge(source: Path, change_dir: Path, base_dir: Callable[[], ContextManager[Path]],
          config: EvidenceConfig, out: Path, ui: list[str]) -> Outcome:
    """Render the scenarios without and with the change, and say what the change did.

    `source` is the agent's evidence, already out of the tree, or absent;
    `base_dir` opens the project directory in a checkout of the base."""
    if not ui and not source.is_dir():
        return Outcome("not_applicable")
    try:
        return _judge(source, change_dir, base_dir, config, out, ui)
    except NoEvidence as exc:
        return Outcome("no_evidence", str(exc))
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

    comparisons = compare(before, render_change("after"), out / "diff", config.varying_messages)
    if fallback:
        for c in comparisons:
            c.new_console_errors, c.new_failed_requests = [], []
        if any(a.get("consoleErrors") or a.get("failedRequests") for a in before):
            raise Inconclusive("the side without the change was seeded by the change's code and logged errors, "
                               "so which errors are the change's cannot be told")
    found = problems(comparisons)
    if any(c.new_console_errors or c.new_failed_requests for c in comparisons):
        _keep_repeated(comparisons, compare(before, render_change("after-again"), out / "diff-again",
                                            config.varying_messages), config.varying_messages)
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
        if shot.get("saw"):
            saw = shot["saw"] if len(shot["saw"]) <= SAW_CHARS else shot["saw"][:SAW_CHARS] + "…"
            lines.append(f"- the agent looked at the before, after and diff images and saw: {as_text(saw)}")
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
