"""Exercise publication boundaries with real git history and a local GitHub fake."""

import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import pr_scorecard as badge

REPO = "schoolhouse-world/app"
BRANCH = "desloppify/webapp-20261127-0800"
STATE = {"scan_path": "projects/webapp", "last_scan": "2026-11-27T08:00:00Z",
         "overall_score": 80.2, "strict_score": 76.4,
         "dimension_scores": {"Code quality": {"score": 85, "strict": 84,
                                                "checks": 100, "failing": 15}}}


class PublicationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.state = self.root / "state"
        self.state.mkdir()
        (self.state / "state-typescript.json").write_text(json.dumps(STATE))
        self.git("init", "-q")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.com")
        (self.repo / "score.txt").write_text("70")
        self.git("add", "score.txt")
        self.git("commit", "-qm", "first")
        self.base = self.git("rev-parse", "HEAD")
        (self.repo / "score.txt").write_text("80")
        self.git("commit", "-qam", "second")
        self.head = self.git("rev-parse", "HEAD")
        self.prs = {1: self.pr(1, BRANCH, self.base),
                    2: self.pr(2, BRANCH + "-next", self.head)}
        self.baseline = self.root / "baseline"
        badge.capture_baseline(self.state, self.baseline)
        self.scans = []
        self.scan_error = False
        self.stale_scan = False
        self.calls = []
        self.parent = None
        self.fail_update = None
        self.reads = {}
        self.mutate = None
        patcher = patch.object(badge, "api", side_effect=self.api)
        patcher.start()
        self.addCleanup(patcher.stop)
        real_command = badge.command
        def command(args, **kwargs):
            if args[:3] == ["gh", "pr", "list"]:
                self.assertNotIn("--search", args)
                prs = [{"number": pr["number"], "headRefName": pr["head"]["ref"]}
                       for pr in self.prs.values()]
                return subprocess.CompletedProcess(args, 0, json.dumps(prs), "")
            if args[0] == "yarn":
                self.assertEqual(args, ["yarn", "install", "--immutable"])
                return subprocess.CompletedProcess(args, 0, "installed", "")
            if args[0] == "desloppify":
                checkout = kwargs["cwd"]
                self.assertEqual(kwargs["env"]["DESLOPPIFY_ROOT"], str(checkout))
                state = checkout / ".desloppify/state-typescript.json"
                self.assertEqual(state.read_bytes(), (self.baseline / state.name).read_bytes())
                self.scans.append(badge.git(checkout, "rev-parse", "HEAD"))
                if not self.stale_scan:
                    data = json.loads(state.read_text())
                    data.update(overall_score=int((checkout / "score.txt").read_text()),
                                last_scan="2026-11-27T10:00:00Z")
                    state.write_text(json.dumps(data))
                return subprocess.CompletedProcess(args, 1 if self.scan_error else 0, "scanned", "")
            return real_command(args, **kwargs)
        runner = patch.object(badge, "command", side_effect=command)
        runner.start()
        self.addCleanup(runner.stop)

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.repo, text=True).strip()

    def pr(self, number, branch, sha):
        return {"number": number, "state": "open", "body": f"Description {number}\n\n<!-- gh-stack -->",
                "head": {"ref": branch, "sha": sha, "repo": {"full_name": REPO}}}

    def api(self, repo, path, payload=None, *, method="GET", missing_ok=False):
        self.assertEqual(repo, REPO)
        self.calls.append((path, method, payload))
        if path.startswith("pulls/"):
            number = int(path.split("/")[1])
            if method == "PATCH":
                if number == self.fail_update:
                    raise RuntimeError("simulated update failure")
                self.prs[number]["body"] = payload["body"]
            else:
                self.reads[number] = self.reads.get(number, 0) + 1
                if self.mutate and self.reads[number] == 2:
                    self.mutate(self.prs[number])
            return copy.deepcopy(self.prs[number])
        if path.startswith("git/ref/heads/"):
            self.assertTrue(missing_ok)
            return {"object": {"sha": self.parent}} if self.parent else None
        if path == "git/blobs":
            return {"sha": "b" * 40}
        if path == "git/trees":
            return {"sha": "c" * 40}
        if path == "git/commits":
            return {"sha": f"{len(self.calls):040x}"}
        if path in {"git/refs", "git/refs/heads/desloppify-scorecards"}:
            return {}
        self.fail(f"unexpected API call {path}")

    def publish(self):
        return badge.publish(REPO, BRANCH, self.repo, self.baseline)

    def test_real_png_published_with_immutable_links_and_provenance(self):
        result = self.publish()
        self.assertEqual(result["status"], "published")
        self.assertEqual(result["prs"], [1, 2])
        self.assertEqual(self.scans, [self.base, self.head])
        self.assertNotEqual(result["snapshots"][0]["url"], result["snapshots"][1]["url"])
        for pr in self.prs.values():
            self.assertTrue(pr["body"].startswith(f"Description {pr['number']}"))
            self.assertIn("<!-- gh-stack -->", pr["body"])
            self.assertIn(pr["head"]["sha"], pr["body"])
            self.assertIn("Subjective scores are inherited", pr["body"])
        tree = next(payload for path, _, payload in self.calls if path == "git/trees")
        manifest = json.loads(tree["tree"][1]["content"])
        self.assertEqual(manifest["source_commit"], self.base)
        self.assertEqual(manifest["last_scan"], "2026-11-27T10:00:00Z")
        self.assertEqual(len(manifest["state_sha256"]), 64)
        self.assertNotIn("issues", manifest)
        commit = next(payload for path, _, payload in self.calls if path == "git/commits")
        self.assertEqual(commit["parents"], [])
        self.assertEqual(self.git("rev-parse", "HEAD"), self.head)
        self.assertEqual(json.loads((self.state / "state-typescript.json").read_text()), STATE)
        manifests = [json.loads(p["tree"][1]["content"]) for path, _, p in self.calls if path == "git/trees"]
        self.assertEqual([m["overall_score"] for m in manifests], [70, 80])
        self.assertEqual(manifests[0]["baseline_sha256"], manifests[1]["baseline_sha256"])
        self.assertEqual(self.git("worktree", "list", "--porcelain").count("worktree "), 1)

    def test_retry_replaces_section_and_artifact_branch_never_force_updates(self):
        self.publish()
        original = self.prs[1]["body"]
        self.parent = "e" * 40
        self.publish()
        self.assertEqual(self.prs[1]["body"].split(badge.START)[0], original.split(badge.START)[0])
        self.assertEqual(original.count(badge.START), 1)
        updates = [p for path, method, p in self.calls if path.startswith("git/refs/heads/")]
        self.assertEqual(len(updates), 2)
        self.assertTrue(all(p["force"] is False for p in updates))

    def test_unpublished_and_dirty_local_work_is_not_scanned(self):
        self.git("commit", "--allow-empty", "-qm", "unpublished")
        (self.repo / "score.txt").write_text("dirty")
        (self.repo / "unfinished.ts").write_text("untracked")
        result = self.publish()
        self.assertEqual(result["status"], "published")
        self.assertEqual(self.scans, [self.base, self.head])
        self.assertEqual((self.repo / "score.txt").read_text(), "dirty")
        self.assertEqual((self.repo / "unfinished.ts").read_text(), "untracked")

    def test_wrong_scope_missing_scores_and_nonfinite_scores_refused(self):
        for change in ({"scan_path": "."}, {"strict_score": None},
                       {"strict_score": float("nan")},
                       {"dimension_scores": {}}):
            with self.subTest(change=change):
                (self.baseline / "state-typescript.json").write_text(json.dumps(STATE | change))
                self.assertEqual(self.publish()["status"], "error")
        self.assertFalse(any(method != "GET" for _, method, _ in self.calls))

    def test_foreign_closed_and_prefix_collision_prs_refused(self):
        for pr in (self.pr(1, BRANCH, self.base) | {"state": "closed"},):
            self.prs[1] = pr
            with self.assertRaisesRegex(ValueError, "does not belong"):
                self.publish()
        self.prs[1] = self.pr(1, BRANCH, self.base)
        self.prs[1]["head"]["repo"]["full_name"] = "someone/app"
        with self.assertRaisesRegex(ValueError, "does not belong"):
            self.publish()

    def test_scan_failure_and_stale_state_never_publish_and_cleanup(self):
        self.scan_error = True
        self.assertEqual(self.publish()["status"], "error")
        self.scan_error = False
        self.stale_scan = True
        self.assertEqual(self.publish()["status"], "error")
        self.assertFalse(any(method != "GET" for _, method, _ in self.calls))
        self.assertEqual(self.git("worktree", "list", "--porcelain").count("worktree "), 1)

    def test_head_change_and_partial_failure_are_visible(self):
        self.mutate = lambda pr: pr["head"].update(sha="f" * 40)
        result = self.publish()
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["prs"], [])
        self.mutate = None
        self.prs = {1: self.pr(1, BRANCH, self.base), 2: self.pr(2, BRANCH + "-next", self.head)}
        self.fail_update = 1
        result = self.publish()
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["prs"], [2])
        self.assertIn("PR #1", result["errors"][0])

    def test_no_prs_skips_without_api_calls(self):
        self.prs = {}
        self.assertEqual(self.publish()["status"], "skipped")
        self.assertEqual(self.calls, [])

    def test_discovery_filters_prefix_collisions(self):
        self.prs[3] = self.pr(3, BRANCH + "0", self.head)
        self.assertEqual(self.publish()["prs"], [1, 2])
        self.assertFalse(any(path == "pulls/3" for path, _, _ in self.calls))

    def test_bad_markers_preserve_body(self):
        self.prs[1]["body"] += badge.START
        body = self.prs[1]["body"]
        result = self.publish()
        self.assertEqual(result["status"], "error")
        self.assertEqual(self.prs[1]["body"], body)
        self.assertEqual(result["prs"], [2])


class APIAndReportTests(unittest.TestCase):
    def test_timeout_kills_scanner_descendants(self):
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "child-survived"
            child = f"import time; from pathlib import Path; time.sleep(1); Path({str(marker)!r}).touch()"
            parent = f"import subprocess,sys,time; subprocess.Popen([sys.executable, '-c', {child!r}]); time.sleep(30)"
            with self.assertRaises(subprocess.TimeoutExpired):
                badge.command([sys.executable, "-c", parent], timeout=0.2)
            time.sleep(1.1)
            self.assertFalse(marker.exists())

    def test_nightly_epilogue_fails_job_when_badge_fails_after_successful_pr(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "bin").mkdir()
            executable = root / "bin/python"
            executable.write_text("#!/bin/sh\nexit 1\n")
            executable.chmod(0o755)
            report = root / "report.json"
            report.write_text(json.dumps({"outcome": "PROGRESS", "pr_number": 1, "pr_numbers": [1]}))
            script = Path(__file__).with_name("nightly-desloppify.sh").read_text()
            epilogue = script[script.index('echo "run rc=$rc report=$report"'):]
            env = {**os.environ, "DESLOPPIFY_VENV": str(root), "report": str(report),
                   "HERE": tmp, "REPO": REPO, "branch": BRANCH, "dir": tmp,
                   "scorecard_baseline": tmp, "WORK_ROOT": tmp, "SOURCE": "desloppify",
                   "INTEGRATION_BRANCH": "chris-agentic-looping"}
            out = subprocess.run(["bash", "-c", 'rc=0; workspace_ok() { return 0; };\n' + epilogue],
                                 env=env, capture_output=True, text=True, timeout=10)
            self.assertEqual(out.returncode, 1, out.stdout + out.stderr)
            self.assertIn("open against chris-agentic-looping", out.stdout)
            self.assertIn("scorecard publication failed", out.stdout)

    def test_quality_source_skips_scorecard_capture_and_publication(self):
        script = Path(__file__).with_name("nightly-desloppify.sh").read_text()
        start = script.index('if [ "$SOURCE" = desloppify ]; then\n  scorecard_baseline=')
        capture = script[start:script.index("\n\nrun_once()", start)]
        dispatch_at = script.index('if [ "$SOURCE" = quality ]; then\n  quality_night\n')
        dispatch = script[dispatch_at:script.index("fi\n", dispatch_at) + 3]
        self.assertLess(dispatch_at, script.index('echo "run rc=$rc report=$report"'),
                        "a quality night must leave before the scorecard epilogue")
        with tempfile.TemporaryDirectory() as tmp:
            env = {**os.environ, "SOURCE": "quality", "report": tmp + "/report.json",
                   "DESLOPPIFY_VENV": "/missing-scorecard-runtime", "rc": "0"}
            for status in (0, 7):
                prefix = f'quality_night() {{ echo QUALITY_NIGHT; return {status}; }};\n'
                out = subprocess.run(["bash", "-uc", prefix + capture + "\n" + dispatch],
                                     env=env, capture_output=True, text=True, timeout=10)
                self.assertEqual(out.returncode, status, out.stdout + out.stderr)
                self.assertIn("QUALITY_NIGHT", out.stdout)
                self.assertNotIn("scorecard", out.stderr)

    def test_api_uses_json_stdin_and_only_treats_404_as_absence(self):
        with patch.object(badge, "command") as run:
            run.return_value = subprocess.CompletedProcess([], 0, '{"sha":"ok"}', "")
            badge.api(REPO, "pulls/1", {"body": "quotes ' $()\nnew line"}, method="PATCH")
            self.assertEqual(json.loads(run.call_args.kwargs["data"])["body"], "quotes ' $()\nnew line")
            self.assertIn("--input", run.call_args.args[0])
            run.return_value = subprocess.CompletedProcess([], 1, "", "HTTP 404")
            self.assertIsNone(badge.api(REPO, "git/ref/heads/desloppify-scorecards", missing_ok=True))
            run.return_value = subprocess.CompletedProcess([], 1, "", "HTTP 403")
            with self.assertRaises(RuntimeError):
                badge.api(REPO, "git/ref/heads/desloppify-scorecards", missing_ok=True)

    def test_failure_keeps_code_outcome_and_prs_in_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            report = Path(tmp) / "report.json"
            report.write_text(json.dumps({"outcome": "PROGRESS", "pr_numbers": [1, 2]}))
            argv = ["pr_scorecard", "publish", "--repo", REPO, "--run-branch", BRANCH,
                    "--dir", tmp, "--baseline", tmp, "--report", str(report)]
            with patch("sys.argv", argv), patch.object(badge, "publish", side_effect=RuntimeError("network")):
                self.assertEqual(badge.main(), 1)
            result = json.loads(report.read_text())
            self.assertEqual(result["outcome"], "PROGRESS")
            self.assertEqual(result["pr_numbers"], [1, 2])
            self.assertEqual(result["scorecard"]["status"], "error")


if __name__ == "__main__":
    unittest.main()
