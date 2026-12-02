"""Before/after evidence: what refuses a change, what the PR shows, and that it never lands in one."""

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import evidence

CONFIG = evidence.EvidenceConfig(dir="src/__quality_evidence__", seed="true", server="true", port=3999,
                                 user_env="DEV_FAKE_USER_ID", env={"BASE": "http://localhost:{port}"},
                                 env_template=".env.template")

assert evidence.new_messages(["GET :3100/a 404 after 812ms"], ["GET :3100/a 404 after 905ms"]) == [], \
    "the same message with different numbers is not new"
assert evidence.new_messages(["a"], ["a", "b"]) == ["b"]

shots = [evidence.Shot("ok", "desktop", "/x"),
         evidence.Shot("errs", "desktop", "/y", new_console_errors=["TypeError: boom"]),
         evidence.Shot("reqs", "mobile", "/z", new_failed_requests=["500 GET /api"]),
         evidence.Shot("broke", "desktop", "/w", after_error="Timeout"),
         evidence.Shot("both", "desktop", "/v", before_error="Timeout", after_error="Timeout"),
         evidence.Shot("moved", "desktop", "/u", changed_ratio=0.4)]
found = evidence.problems(shots)
assert len(found) == 3, found
assert not any("moved" in f for f in found), "a visual difference is shown, not refused"
assert not any("both" in f for f in found), "a page broken on both sides is not the change's"

with tempfile.TemporaryDirectory() as tmp:
    project = Path(tmp)
    (project / ".env.template").write_text("PRESET=\nNEEDED=\n# comment\nlower=x\n")
    os.environ["PRESET"] = "kept"
    env = evidence.server_env(CONFIG, project, 7)
    del os.environ["PRESET"]
    assert env["NEEDED"] == "quality-placeholder" and env["PRESET"] == "kept", \
        "template keys the environment lacks get placeholders; set ones are kept"
    assert env["BASE"] == "http://localhost:3999" and env["DEV_FAKE_USER_ID"] == "7"
    os.environ["GH_TOKEN"] = "secret"
    try:
        assert "GH_TOKEN" not in evidence.server_env(CONFIG, project, 7), "the app under test never sees the runner's token"
        out = subprocess.run(evidence.seed_command(evidence.EvidenceConfig(
            dir="d", seed='printf "%s" "${GH_TOKEN:-absent}"', server="x", port=1, user_env="U")),
            capture_output=True, text=True, check=True)
        assert out.stdout == "absent", "nor does the seed"
    finally:
        del os.environ["GH_TOKEN"]

    evidence_dir = project / CONFIG.dir
    evidence_dir.mkdir(parents=True)
    (evidence_dir / "seed.test.ts").write_text("seed")
    keep = project / "kept"
    assert evidence.stash(project, CONFIG, keep) and not evidence_dir.exists() and (keep / "seed.test.ts").exists(), \
        "the evidence leaves the tree before any check runs"
    placed = evidence.place(keep, project, CONFIG)
    assert (placed / "seed.test.ts").read_text() == "seed" and (keep / "seed.test.ts").exists()

assert evidence.committed(["projects/webapp/src/__quality_evidence__/seed.test.ts", "projects/webapp/src/a.ts"],
                          "projects/webapp", CONFIG) == ["projects/webapp/src/__quality_evidence__/seed.test.ts"]
assert evidence.committed(["projects/webapp/src/a.ts"], "projects/webapp", CONFIG) == []

summary = {"shots": [{"scenario": "tutor dashboard", "viewport": "desktop", "path": "/tutor",
                      "before": "/x/b.png", "after": "/x/a.png", "diff": "/x/d.png", "changed_ratio": 0.0},
                     {"scenario": "learner", "viewport": "mobile", "path": "/learn", "before": None,
                      "after": "/x/a2.png", "diff": None, "after_error": None,
                      "before_error": "no capture without the change", "new_console_errors": ["boom"]}],
           "files": {"seed.test.ts": "createTutor()", "scenarios.json": "[]"}}
names = [n for _, n in evidence.assets(summary, 17193)]
assert names == ["pr-17193-tutor-dashboard-desktop-before.png", "pr-17193-tutor-dashboard-desktop-after.png",
                 "pr-17193-tutor-dashboard-desktop-diff.png", "pr-17193-learner-mobile-after.png"], names
body = evidence.render_testing(summary, [], 17193, "o/r")
assert "https://github.com/o/r/releases/download/pr-assets/pr-17193-tutor-dashboard-desktop-after.png" in body
assert "createTutor()" in body, "reviewers can see what the scenario was built from"
assert "boom" in body
none = evidence.render_testing(None, ["no before/after evidence: the seed failed: x"], 1, "o/r")
assert "the seed failed" in none

pw = os.environ.get("EVIDENCE_NODE_PATH") or "/usr/local/lib/node_modules"
if shutil.which("node") and Path(pw, "playwright").exists():
    with tempfile.TemporaryDirectory() as tmp:
        site = Path(tmp, "site")
        site.mkdir()
        (site / "index.html").write_text("<h1>hi</h1><script>console.error('boom')</script>")
        config = evidence.EvidenceConfig(dir="e", seed="true", port=18766, user_env="WHO",
                                         server=f"cd {site} && exec python3 -m http.server {{port}}")
        out = Path(tmp, "out")
        results = evidence.capture_side(config, Path(tmp), [{"name": "home", "path": "/", "user": "u",
                                        "viewports": [{"name": "desktop", "width": 400, "height": 300}]}],
                                        {"u": 1}, out, Path(tmp, "log"))
        assert results[0]["screenshot"] == "u/home-desktop.png" and (out / "u" / "home-desktop.png").exists(), results
        assert any("boom" in e for e in results[0]["consoleErrors"])
        missing = evidence.capture_side(config, Path(tmp), [{"name": "x", "path": "/", "user": "ghost"}],
                                        {"u": 1}, out, Path(tmp, "log"))
        assert all("no user 'ghost'" in r["error"] for r in missing)
        print("test_evidence: rendered a real page")

print("test_evidence: evidence pinned")
