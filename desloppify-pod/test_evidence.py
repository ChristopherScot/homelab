"""Before/after evidence: what refuses a change, what is inconclusive, what the PR shows, and that it never lands in one."""

import contextlib
import json
import os
import shutil
import signal
import subprocess
import tempfile
import time
from pathlib import Path

import evidence
import procs

CONFIG = evidence.EvidenceConfig(dir="src/__quality_evidence__", seed="true", server="true",
                                 act_as={"env": "DEV_FAKE_USER_ID"}, env={"BASE": "http://localhost:{port}"},
                                 env_template=".env.template")

assert evidence.new_messages(["GET localhost:3100/a 404 after 812ms"], ["GET localhost:3999/a 404 after 905ms"], ()) == [], \
    "the same message with a different port or timing is not new"
assert evidence.new_messages(["404 GET /api/x"], ["500 GET /api/x"], ()) == ["500 GET /api/x"], \
    "a different status is a different failure"
assert evidence.new_messages(["a"], ["a", "b"], ()) == ["b"]
assert evidence.new_messages(["x"], ["x"] * 5, ()) == ["x"], "an error that fires far more often is new"
assert evidence.new_messages(["x", "x"], ["x"] * 3, ()) == [], "one that fires about as often is not"
assert evidence.new_messages(["GET /chunk/a1b2c3d4e5.js"], ["GET /chunk/9f8e7d6c5b.js"], ()) == []
assert evidence.new_messages(["500 GET /api/series/3/sessions"], ["500 GET /api/series/8/sessions"], ()) == [], \
    "a record id in a path is not what makes a failure new"
import json  # noqa: E402

app = evidence.EvidenceConfig.from_profile(
    json.loads((Path(__file__).parent.parent / "quality-pod" / "profile.json").read_text())["evidence"])
hydration = ('Warning: Prop `%s` did not match. Server: %s Client: %s%s className '
             '"css-{} e1pn5hga1" "css-{} e1pn5hga1"\n    at div')
base_side = [hydration.format("k2x9qa-InputSelect", "1v7mzt-InputSelect")]
assert evidence.new_messages(base_side, [hydration.format("dqz7x2-InputSelect", "1dlig4k-InputSelect")],
                             app.varying_messages) == [], \
    "the app's profile makes Emotion's dev class hashes noise: they embed the checkout path"
assert evidence.new_messages(base_side, [hydration.format("fwtyal-debugButtonStyles", "o6ykpc-debugButtonStyles")],
                             app.varying_messages) != [], "a hydration warning on a different component is still new"
assert evidence.new_messages(base_side, [hydration.format("123s-InputSelect", "1dlig4k-InputSelect")],
                             app.varying_messages) == [], "a hash that looks like a timing is still a hash"
assert evidence.new_messages(["css-loader failed"], ["css-modules failed"], app.varying_messages) != [], \
    "a word that only looks like a class name is not noise"
assert evidence.new_messages(base_side, [hydration.format("dqz7x2-InputSelect", "1dlig4k-InputSelect")], ()) != [], \
    "without the profile's patterns, class names are compared as written"
for bad in ([["x", "y"]], [{"pattern": "x", "as": "y"}], [{"pattern": "(", "as": "y", "why": "z"}]):
    try:
        evidence.EvidenceConfig.from_profile({"dir": "d", "seed": "s", "server": "x", "act_as": {"env": "U"},
                                              "varying_messages": bad})
        raise AssertionError(f"{bad} was accepted")
    except ValueError:
        pass

for bad, why in (({"dir": "d", "seed": "s", "server": "x"}, "act_as is required"),
                 ({"dir": "d", "seed": "s", "server": "x", "act_as": {"cookie": "c"}}, "only env is supported")):
    try:
        evidence.EvidenceConfig.from_profile(bad)
        raise AssertionError(why)
    except ValueError:
        pass
assert CONFIG.ignore_line("projects/webapp") == "/projects/webapp/src/__quality_evidence__/"


def comparison(name, **kw):
    return evidence.Comparison(name, "desktop", f"/{name}", f"{name}-desktop", **kw)


found = evidence.problems([comparison("ok"), comparison("errs", new_console_errors=["TypeError: boom"]),
                           comparison("reqs", new_failed_requests=["500 GET /api"]),
                           comparison("down", before_status=200, after_status=500),
                           comparison("moved", changed_ratio=0.4),
                           comparison("base-broken", before_error="Timeout", after_status=500)])
assert len(found) == 3, found
assert not any("moved" in f for f in found), "a visual difference is shown, not refused"
assert not any("base-broken" in f for f in found), "a page the base could not render is not compared"
for unjudgeable, why in (([comparison("t", after_error="Timeout 300000ms exceeded")],
                          "a page that never loads with the change says nothing about it"),
                         ([comparison("b", before_error="x")], "with nothing compared there is no verdict")):
    try:
        evidence.problems(unjudgeable)
        raise AssertionError(why)
    except evidence.Inconclusive:
        pass

with tempfile.TemporaryDirectory() as tmp:
    project = Path(tmp)
    (project / ".env.template").write_text("PRESET=\nNEEDED=\n# comment\nlower=x\n")
    os.environ["PRESET"] = "kept"
    env = evidence.server_env(CONFIG, project, "7", 3999)
    del os.environ["PRESET"]
    assert env["NEEDED"] == "quality-placeholder" and env["PRESET"] == "kept", \
        "template keys the environment lacks get placeholders; set ones are kept"
    assert env["BASE"] == "http://localhost:3999" and env["DEV_FAKE_USER_ID"] == "7"
    os.environ["GH_TOKEN"] = "secret"
    try:
        assert "GH_TOKEN" not in evidence.server_env(CONFIG, project, "7", 1), \
            "the app under test never sees the runner's token"
        out = subprocess.run(evidence.seed_command(evidence.EvidenceConfig(
            dir="d", seed='printf "%s %s" "${GH_TOKEN:-absent}" "$QUALITY_EVIDENCE_USERS"', server="x",
            act_as={"env": "U"}), Path("/u.json")), capture_output=True, text=True, check=True)
        assert out.stdout == "absent /u.json", "nor does the seed, which is told where to write its users"
    finally:
        del os.environ["GH_TOKEN"]

    evidence_dir = project / CONFIG.dir
    evidence_dir.mkdir(parents=True)
    (evidence_dir / "seed.test.ts").write_text("seed")
    keep = project / "kept"
    assert evidence.stash(project, CONFIG, keep) and not evidence_dir.exists() and (keep / "seed.test.ts").exists(), \
        "the evidence leaves the tree before any check runs"
    evidence_dir.mkdir(parents=True)
    evidence.clear(project, CONFIG)
    assert not evidence_dir.exists(), "a reused clone loses a previous run's evidence"

assert evidence.committed(["projects/webapp/src/__quality_evidence__/seed.test.ts", "projects/webapp/src/a.ts"],
                          "projects/webapp", CONFIG) == ["projects/webapp/src/__quality_evidence__/seed.test.ts"]
assert evidence.committed(["projects/webapp/src/a.ts"], "projects/webapp", CONFIG) == []
with tempfile.TemporaryDirectory() as tmp:
    for kept in ("projects/webapp/src/A.tsx", "projects/webapp/src/a.ts", "other/B.tsx"):
        Path(tmp, kept).parent.mkdir(parents=True, exist_ok=True)
        Path(tmp, kept).write_text("x")
    routes = evidence.EvidenceConfig(dir="d", seed="s", server="x", act_as={"env": "U"},
                                     render_when_deleted=("src/app/*/page.tsx", "src/pages/*.tsx"))
    assert evidence.ui_files(Path(tmp), "projects/webapp", [
        "projects/webapp/src/A.tsx", "projects/webapp/src/a.ts", "other/B.tsx",
        "projects/webapp/src/Deleted.tsx", "projects/webapp/src/app/tutor/page.tsx",
        "projects/webapp/src/pages/old.tsx", "projects/webapp/src/gone.css",
        "projects/webapp/src/app/a/b/page.tsx", "projects/webapp/src/pages/admin/users.tsx"], routes) == [
        "projects/webapp/src/A.tsx", "projects/webapp/src/app/tutor/page.tsx",
        "projects/webapp/src/pages/old.tsx", "projects/webapp/src/gone.css",
        "projects/webapp/src/app/a/b/page.tsx", "projects/webapp/src/pages/admin/users.tsx"], \
        "a deleted component has nothing to render, but a deleted route or stylesheet changes what pages show"
    assert evidence.ui_files(Path(tmp), "projects/webapp", ["projects/webapp/src/app/tutor/page.tsx"], CONFIG) == [], \
        "which deleted files are routes is the profile's to say"

with tempfile.TemporaryDirectory() as tmp:
    source = Path(tmp)
    for raw, why in (("not json", "unreadable"), ("{}", "not a list"), ('[{"name": "a", "path": "/"}]', "no user"),
                     ('[{"name": "a", "path": "x", "user": "u"}]', "relative path"),
                     ('[{"name": "a b", "path": "/", "user": "u"}, {"name": "a-b", "path": "/", "user": "u"}]',
                      "two shots with one file name")):
        (source / "scenarios.json").write_text(raw)
        try:
            evidence.load_scenarios(source)
            raise AssertionError(why)
        except evidence.NoEvidence:
            pass
    (source / "scenarios.json").write_text('{"not_visible": "removes unused exports only"}')
    try:
        evidence.load_scenarios(source)
        raise AssertionError("a declaration in place of scenarios was accepted")
    except evidence.NoEvidence:
        pass
    (source / "scenarios.json").write_text('[{"name": "Tutor home", "path": "/tutor", "user": "t"}]')
    [loaded] = evidence.load_scenarios(source)
    assert [v["id"] for v in loaded["viewports"]] == ["Tutor-home-desktop", "Tutor-home-mobile"], \
        "defaults and file names are settled once, before anything renders"

summary = {"status": "compared", "ui": ["projects/webapp/src/Tutor.tsx"],
           "shots": [{"scenario": "tutor dashboard", "viewport": "desktop", "id": "tutor-dashboard-desktop",
                      "path": "/tutor", "before": "/x/b.png", "after": "/x/a.png", "diff": "/x/d.png",
                      "changed_ratio": 0.0, "before_error": None},
                     {"scenario": "learner", "viewport": "mobile", "id": "learner-mobile", "path": "/learn",
                      "before": None, "after": "/x/a2.png", "diff": None,
                      "before_error": "no capture without the change", "new_console_errors": ["boom"]}],
           "files": {"seed.test.ts": "createTutor()", "scenarios.json": "[]"}}
names = [n for _, n in evidence.assets(summary, 17193)]
assert names == ["pr-17193-tutor-dashboard-desktop-before.png", "pr-17193-tutor-dashboard-desktop-after.png",
                 "pr-17193-tutor-dashboard-desktop-diff.png", "pr-17193-learner-mobile-after.png"], names
body = evidence.render_testing(summary, 17193, "o/r")
assert "https://github.com/o/r/releases/download/pr-assets/pr-17193-tutor-dashboard-desktop-after.png" in body
assert "createTutor()" in body, "reviewers can see what the scenario was built from"
assert "`projects/webapp/src/Tutor.tsx`" in body and "`/tutor`" in body, \
    "reviewers can see the UI files changed beside the pages rendered"
partial = evidence.render_testing(summary, 17193, "o/r", uploaded={"pr-17193-tutor-dashboard-desktop-after.png"})
assert "desktop-before.png" not in partial and "desktop-after.png" in partial, "only uploaded images are linked"


shot = {"id": "home-desktop", "scenario": "home", "viewport": "desktop", "path": "/", "changed_ratio": 0.0009}
files = {"before": "/p/b.png", "after": "/p/a.png", "diff": "/p/d.png"}
shown = evidence.Manifest("tree-1", {"home-desktop": {**files, "changed_ratio": 0.2}})
looked = {"shot": "home-desktop", "changed": True, "saw": "the header is now blue"}


def screens(said=(looked,), opened=frozenset(files.values()), manifest=shown, version="tree-1", shots=(shot,)):
    return evidence.screens_problems(list(shots), list(said), set(opened), manifest, version)


assert screens() == [], "an agent that opened every image and describes the change it was shown has looked, " \
    "however the gate's own render of the page came out"
assert "never rendered" in screens(manifest=None)[0]
assert "different version" in screens(version="tree-2")[0], \
    "a preview of an earlier version of the change says nothing about the one committed"
assert "never previewed" in screens(manifest=evidence.Manifest("tree-1", {}))[0]
[unopened] = screens(opened={"/p/b.png", "/p/a.png"})
assert "never opened its diff image" in unopened, unopened
assert screens(opened={"/p/b.png", "/p/./a.png", "/p//d.png"}) == [], "the same file by another spelling was opened"
[silent] = screens(said=())
assert "did not say" in silent, silent
[wrong] = screens(said=({**looked, "changed": False},))
assert "did not change" in wrong and "20.00%" in wrong, "a page that differed is not unchanged because the agent says so"
noise = evidence.Manifest("tree-1", {"home-desktop": {**files, "changed_ratio": 0.0002}})
assert screens(said=({**looked, "changed": False},), manifest=noise) == [], "rendering noise is no change"
assert screens(said=(), opened=(), manifest=evidence.Manifest("tree-1", {}),
               shots=({**shot, "before_error": "Timeout"},)) == [], \
    "a page the base could not render has no before to look at"

with tempfile.TemporaryDirectory() as tmp:
    assert evidence.Manifest.read(Path(tmp)) is None
    shown.write(Path(tmp))
    assert evidence.Manifest.read(Path(tmp)) == shown
    Path(tmp, evidence.Manifest.FILE).write_text("[]")
    assert evidence.Manifest.read(Path(tmp)) is None, "a manifest that is not one is no preview"

with tempfile.TemporaryDirectory() as tmp:
    seeds = Path(tmp)
    (seeds / "seed.test.ts").write_text("one")
    (seeds / "sub").mkdir()
    (seeds / "sub" / "scenarios.json").write_text("[]")
    first = evidence.digest(seeds)
    assert evidence.digest(seeds) == first
    (seeds / "seed.test.ts").write_text("two")
    assert evidence.digest(seeds) != first, "a seed edited after the preview is a different version"

assert evidence.screens_from({"output": {"screens": [looked, "junk"]}}) == [looked]
assert evidence.screens_from({"output": {"screens": "x"}}) == [] and evidence.screens_from(None) == []

summary = {"shots": [dict(shot), {**shot, "id": "other"}]}
evidence.attach_screens(summary, [looked, {"shot": "other", "saw": 3}, "junk"])
assert summary["shots"][0]["saw"] == "the header is now blue" and "saw" not in summary["shots"][1]
long_saw = evidence.render_testing({"status": "compared", "ui": [], "notes": [], "files": {},
                                    "shots": [{**shot, "saw": "x" * 2000}]}, 1, "o/r")
assert "x" * 501 not in long_saw and "x" * 500 in long_saw, "what the agent saw is capped in the PR"

outcome = evidence.Outcome("compared", "", problems=["home: new console error"],
                           summary={"shots": [{**shot, **files, "new_console_errors": ["boom"]}]})
told = evidence.describe_preview(outcome)
assert all(f in told for f in files.values()) and "boom" in told and "new console error" in told, told
assert "(no visible change)" in told, "the agent is told the share of pixels that differs is noise"


def judged(tmp: Path, seed: str, server: str, scenarios: str = '[{"name": "home", "path": "/", "user": "u", '
           '"viewports": [{"name": "desktop", "width": 400, "height": 300}]}]', reset: str = "true"):
    change, base, source = tmp / "change", tmp / "base", tmp / "kept"
    for d in (change, base, source):
        d.mkdir(exist_ok=True)
    (source / "scenarios.json").write_text(scenarios)
    config = evidence.EvidenceConfig(dir="e", seed=seed, server=server, act_as={"env": "WHO"}, reset=(reset,))

    @contextlib.contextmanager
    def base_dir():
        yield base

    outcome = evidence.judge(source, change, base_dir, config, tmp / "out", ["A.tsx"])
    assert not (change / "e").exists() and not (base / "e").exists(), "the evidence is removed on every path"
    return outcome


with tempfile.TemporaryDirectory() as tmp:
    t = Path(tmp)
    failed = judged(t, "exit 1", "true")
    assert failed.status == "no_evidence" and "the seed failed" in failed.reason, failed
    hostile = {"status": "compared", "ui": ["a`b.tsx"], "notes": ["**3 of 3** @someone"],
               "shots": [{"scenario": "@someone [x](y)", "viewport": "**wide**", "id": "s-wide",
                          "path": "/a`b", "before_error": "![i](j)", "new_console_errors": ["boom ``` @someone"]}],
               "files": {"seed.test.ts": "x\n```\n**escaped** @someone\n```\n"}}
    page = evidence.render_testing(hostile, 1, "o/r")
    assert "@someone [x](y)" not in page and "**wide**" not in page and "![i](j)" not in page \
        and "**3 of 3**" not in page, "no name, error or note the agent wrote renders as markup"
    fence = next(line for line in page.splitlines() if line.startswith("```") and line.endswith("ts"))
    assert len(fence) - 2 > 3, "a seed file's own backticks cannot close its code block"
    checked = evidence.Outcome("no_evidence", "see ![x](y) **3 of 3** @someone").check()
    assert "![x](y)" not in checked and "**3 of 3**" not in checked and "@someone" not in checked, \
        "nor through the gate's checks, which the PR lists too"
    assert judged(t, "true", "true", scenarios="{").status == "no_evidence"
    saved = evidence.SEED_TIMEOUT_S
    evidence.SEED_TIMEOUT_S = 1
    try:
        slow = judged(t, "sleep 5", "true")
    finally:
        evidence.SEED_TIMEOUT_S = saved
    assert slow.status == "inconclusive" and "timed out" in slow.reason, \
        "a seed that runs out of time says nothing about the seed"
    marker = t / "late-write"
    evidence.SEED_TIMEOUT_S = 1
    try:
        judged(t, f"(sleep 2; touch {marker}) & sleep 10", "true")
    finally:
        evidence.SEED_TIMEOUT_S = saved
    time.sleep(3)
    assert not marker.exists(), "nothing a timed-out seed started goes on writing after it"

    interrupted = t / "late-write-interrupted"
    signal.signal(signal.SIGALRM, lambda *_: (_ for _ in ()).throw(SystemExit(1)))
    signal.alarm(1)
    try:
        procs.run_group(["bash", "-c", f"(sleep 2; touch {interrupted}) & sleep 10"], 30)
        raise AssertionError("the interruption did not reach run_group")
    except SystemExit:
        pass
    finally:
        signal.alarm(0)
    time.sleep(3)
    assert not interrupted.exists(), "nor does anything an interrupted step started"
    writes = 'echo \'{"u": 1}\' > "$QUALITY_EVIDENCE_USERS"'
    down = judged(t, writes, "exit 3")
    assert down.status == "inconclusive" and "exited with 3" in down.reason, \
        "a server that never serves is the pod's fault, not a verdict"
    reset_fails = judged(t, writes, "true", reset="exit 1")
    assert reset_fails.status == "inconclusive", reset_fails

port = evidence.free_port()
holder = subprocess.Popen(["bash", "-c", f"trap '' TERM; exec python3 -c \"import socket,time,signal; "
                           f"signal.signal(signal.SIGTERM, signal.SIG_IGN); s=socket.socket(); "
                           f"s.bind(('127.0.0.1', {port})); s.listen(); time.sleep(600)\""],
                          start_new_session=True)
waited = time.monotonic()
while not evidence.accepting(port):
    assert time.monotonic() - waited < 30, "the holder never listened"
    time.sleep(0.1)
evidence.stop(holder, port)
assert not evidence.accepting(port), "a stopped server's whole group is gone and its port is free, even one ignoring SIGTERM"

pw = os.environ.get("EVIDENCE_NODE_PATH") or "/usr/local/lib/node_modules"
if shutil.which("node") and Path(pw, "playwright").exists():
    with tempfile.TemporaryDirectory() as tmp:
        t = Path(tmp)
        site = t / "site"
        site.mkdir()
        (site / "index.html").write_text("<h1>hi</h1><script>console.error('boom')</script>")
        log = t / "order"
        server = f"cd {site} && exec python3 -m http.server {{port}} --bind 127.0.0.1"
        seed = f'echo "seed $(basename "$PWD")" >> {log}; echo \'{{"u": 1}}\' > "$QUALITY_EVIDENCE_USERS"'
        outcome = judged(t, seed, server, reset=f"test -d {{dir}} && echo reset >> {log}")
        assert outcome.status == "compared" and outcome.problems == [], outcome
        assert log.read_text().split("\n")[:4] == ["reset", "seed base", "reset", "seed change"], \
            "the base renders first, and each side starts from reset state seeded by its own tree"
        [shot] = outcome.summary["shots"]
        assert Path(shot["before"]).exists() and Path(shot["after"]).exists() and shot["changed_ratio"] == 0.0, shot

        flaky = t / "flaky"
        flaky_seed = (f'n=$(cat {flaky} 2>/dev/null || echo 0); echo $((n + 1)) > {flaky}; '
                      f'[ "$n" -lt 1 ] && echo \'{{"u": 1}}\' > "$QUALITY_EVIDENCE_USERS"')
        later = judged(t, flaky_seed, server)
        assert later.status == "inconclusive" and "after it had run" in later.reason, \
            "a seed that ran once and then fails is the pod's doing, not the agent's"
        base_only_fails = (f'if [ "$(basename "$PWD")" = base ]; then exit 1; fi; '
                           'echo \'{"u": 1}\' > "$QUALITY_EVIDENCE_USERS"')
        fell_back = judged(t, base_only_fails, server)
        assert fell_back.status == "inconclusive" and "seeded by the change's code" in fell_back.reason, \
            "errors on a base the change's code seeded cannot excuse or condemn the change"

        (site / "index.html").write_text("<h1>hi</h1><script>console.error('boom')</script>")
        broke = t / "broke"
        broke.mkdir()
        (broke / "index.html").write_text("<h1>hi</h1><script>console.error('boom'); "
                                          "console.error('new trouble')</script>")
        two = (f'if [ "$(basename "$PWD")" = change ]; then cd {broke}; else cd {site}; fi; '
               "exec python3 -m http.server {port} --bind 127.0.0.1")
        refused = judged(t, seed, two)
        assert refused.status == "compared" and any("new trouble" in p for p in refused.problems), refused
        assert not any("boom" in p for p in refused.problems), "an error the base also logs is not the change's"
        agent = t / "agent"
        (agent / "e").mkdir(parents=True)
        (agent / "e" / "scenarios.json").write_text('[{"name": "home", "path": "/", "user": "u", '
                                                    '"viewports": [{"name": "desktop", "width": 400, "height": 300}]}]')
        (agent / "e" / "seed.sh").write_text("draft")
        before_preview = sorted((p.relative_to(agent).as_posix(), p.read_bytes()) for p in agent.rglob("*") if p.is_file())
        base_tree = t / "base-tree"
        base_tree.mkdir()
        preview_config = evidence.EvidenceConfig(dir="e", seed=seed, server=server, act_as={"env": "WHO"},
                                                 reset=("true",))
        previewed = evidence.preview(agent, base_tree, preview_config, t / "preview", "tree-1")
        assert previewed.status == "compared", previewed
        assert sorted((p.relative_to(agent).as_posix(), p.read_bytes()) for p in agent.rglob("*") if p.is_file()) \
            == before_preview, "the agent's seed and scenarios are back as it left them"
        assert not (base_tree / "e").exists() and not (t / "preview-agent").exists(), \
            "nothing is left in the base, nor the copy kept while rendering"
        manifest = evidence.Manifest.read(t / "preview")
        assert manifest.version == "tree-1" and set(manifest.shots) == {"home-desktop"}, manifest
        shown_files = manifest.shots["home-desktop"]
        assert all(Path(shown_files[k]).exists() for k in ("before", "after", "diff")), \
            "every image it lists is there to open"
        assert shown_files["changed_ratio"] == 0.0, shown_files
        shutil.move(str(agent / "e"), str(t / "preview-agent"))
        assert evidence.preview(agent, base_tree, preview_config, t / "preview", "tree-1").status == "compared"
        assert (agent / "e" / "seed.sh").read_text() == "draft", \
            "a preview killed mid-render leaves the agent's files where the next one puts them back"
        shutil.copytree(agent / "e", t / "preview-agent")
        (agent / "e" / "seed.sh").write_text("edited after the kill")
        assert evidence.preview(agent, base_tree, preview_config, t / "preview", "tree-1").status == "compared"
        assert (agent / "e" / "seed.sh").read_text() == "edited after the kill", \
            "but never over files the agent has since changed"
        print("test_evidence: judged real pages")
else:
    print(f"test_evidence: SKIPPED the real-page tests: no node, or no playwright under {pw}")

print("test_evidence: evidence pinned")
