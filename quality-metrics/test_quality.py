import io
import json
import tempfile
import unittest
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock, patch

import datadog_export
import github_actions
from collect import collect, history, publish
from metrics import samples

NOW = datetime(2026, 7, 15, tzinfo=UTC)
REPO = {"full_name": "demo/store", "default_branch": "trunk", "id": 55}


def report(run, app="apps/web", covered=80):
    return {
        "app_path": app,
        "service": "web",
        "revision": f"{run:040x}",
        "run_id": str(run),
        "run_attempt": "1",
        "coverage": {"covered": covered, "total": 100, "unit": "lines"},
        "functions": [
            {
                "file": "src/page.ts",
                "name": f"render{run}",
                "line": 7,
                "code_lines": 75,
                "cyclomatic": 12,
                "cognitive": 14,
            }
        ],
        "max_cyclomatic": 12,
        "max_cognitive": 14,
        "functions_over_50_code_lines": 1,
    }


class GitHub:
    def __init__(self):
        self.artifacts = []
        self.responses = {}
        self.downloads = []

    def add(
        self,
        data,
        *,
        event="push",
        result="success",
        sha=None,
        fork=False,
        day=4,
        final_attempt=1,
    ):
        run = int(data["run_id"])
        revision = sha or data["revision"]
        path = "/repos/demo/store/actions"
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as z:
            z.writestr("metrics.json", json.dumps(data))
        self.responses[f"{path}/artifacts/{run}/zip"] = archive.getvalue()
        self.responses[f"{path}/runs/{run}"] = json.dumps(
            {
                "id": run,
                "repository": REPO,
                "head_repository": REPO,
                "status": "completed",
                "event": event,
                "conclusion": result,
                "head_branch": "trunk",
                "head_sha": revision,
                "created_at": f"2026-07-{day:02d}T01:02:03Z",
                "run_attempt": final_attempt,
            }
        )
        self.artifacts.append(
            {
                "id": run,
                "name": "quality-web-1",
                "expired": False,
                "size_in_bytes": len(archive.getvalue()),
                "created_at": f"2026-07-{day:02d}T01:02:03Z",
                "workflow_run": {
                    "repository_id": 55,
                    "head_repository_id": 7 if fork else 55,
                    "head_branch": "trunk",
                    "head_sha": revision,
                    "id": run,
                },
            }
        )

    def get(self, path):
        if "/artifacts?" in path:
            return json.dumps(
                {"total_count": len(self.artifacts), "artifacts": self.artifacts}
            )
        if "/runs?" in path:
            runs = [json.loads(v) for k, v in self.responses.items() if "/runs/" in k]
            return json.dumps({"total_count": len(runs), "workflow_runs": runs})
        if path.endswith("/zip"):
            self.downloads.append(path)
        return self.responses[path]


class QualityTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.archive = Path(tmp.name)
        self.github = GitHub()
        self.send = Mock(return_value=True)

    def sync(self):
        return collect(self.github.get, REPO, self.archive, self.send, NOW)

    def test_personal_account_includes_private_repos_and_owned_forks(self):
        base = {
            "full_name": "demo/store",
            "owner": {"type": "User", "login": "demo"},
            "visibility": "public",
            "archived": False,
            "disabled": False,
            "fork": False,
        }
        private = dict(base, full_name="demo/private", visibility="private")
        fork = dict(private, full_name="demo/fork", fork=True)
        repos = [
            base,
            private,
            fork,
            dict(
                private,
                full_name="demo-team/other",
                owner={"type": "User", "login": "demo-team"},
            ),
            dict(private, owner={"type": "Organization", "login": "demo"}),
            dict(private, visibility="internal"),
            dict(private, visibility=None),
            dict(private, archived=True),
            dict(private, disabled=True),
        ]
        get = Mock(
            return_value=json.dumps({"repositories": repos, "total_count": len(repos)})
        )
        self.assertEqual(
            [base, private, fork],
            list(github_actions.repositories(get, personal_account="Demo")),
        )
        self.assertNotIn(fork, github_actions.repositories(get))

    def test_late_report_and_one_pass_publish_identical_measurements(self):
        self.github.add(report(4, covered=85), day=6)
        self.github.add(report(3, "tools/web", covered=12))
        self.github.add(report(1, covered=70))
        self.assertEqual(0, self.sync())
        self.assertEqual(0, self.sync())
        self.assertEqual(3, len(self.github.downloads))
        self.assertEqual(3, self.send.call_count)
        self.github.add(report(2, covered=90), day=5)
        self.sync()
        late = sorted(call.args[-1] for call in self.send.call_args_list)
        self.assertEqual(4, len(late))
        self.assertIn('file="apps/web/src/page.ts"', "".join(late))
        self.assertIn('file="tools/web/src/page.ts"', "".join(late))
        self.archive = self.archive / "replay"
        self.send.reset_mock()
        self.sync()
        replay = sorted(call.args[-1] for call in self.send.call_args_list)
        self.assertEqual(late, replay)

    def test_downstream_retry_and_pushes_in_the_same_second(self):
        self.github.add(report(2), final_attempt=2)
        self.github.add(report(1))
        self.sync()
        self.assertEqual(1, self.send.call_count)
        self.assertEqual("2", self.send.call_args.args[1]["run_id"])
        self.assertEqual("1", self.send.call_args.args[1]["run_attempt"])

    def test_second_poll_does_not_overwrite_an_occupied_second(self):
        self.github.add(report(1, covered=70))
        self.sync()
        self.github.add(report(2, covered=95))
        self.sync()
        self.assertEqual(1, self.send.call_count)
        self.assertEqual(2, len(list(self.archive.rglob("*.json"))))
        self.assertEqual(1, len(list(self.archive.rglob("*.skipped"))))

    def test_rotation_preserves_newest_and_unsent_reports_per_app(self):
        self.github.add(report(1))
        self.github.add(report(2), day=5)
        self.github.add(report(3, "tools/web"))
        self.sync()
        self.github.add(report(4), day=7)
        collect(self.github.get, REPO, self.archive, None, NOW)
        history(self.archive / REPO["full_name"], NOW.timestamp())
        kept = {
            json.loads(p.read_text())["run_id"] for p in self.archive.rglob("*.json")
        }
        self.assertEqual({"2", "3", "4"}, kept)

    def test_archive_recovery_respects_an_existing_point_from_another_run(self):
        point = {"metric": {"run": "7"}, "value": [456, "123"]}
        with patch("collect.urlopen") as open_url:
            open_url.return_value.__enter__.return_value = io.BytesIO(
                json.dumps({"data": {"result": [point]}}).encode()
            )
            self.assertFalse(
                publish("http://localhost", "demo/store", report(9), 123, "")
            )
            self.assertEqual(1, open_url.call_count)

    def test_untrusted_runs_and_wrong_revision_never_reach_storage(self):
        self.github.add(report(1), event="pull_request")
        self.github.add(report(2), fork=True)
        self.github.add(report(3), result="failure")
        self.github.add(report(4), sha="7" * 40)
        self.github.add(report(5))
        self.assertEqual(1, self.sync())
        self.assertEqual(2, len(self.github.downloads))
        self.assertEqual(1, len(list(self.archive.rglob("*.json"))))
        self.assertEqual(1, self.send.call_count)
        self.assertEqual("5", self.send.call_args.args[1]["run_id"])

    def test_failed_upload_retries_from_archive(self):
        self.github.add(report(1))
        self.send.side_effect = [OSError(), True]
        with self.assertRaises(OSError):
            self.sync()
        self.sync()
        self.assertEqual(1, len(self.github.downloads))
        self.assertEqual(2, self.send.call_count)

    def test_datadog_sends_only_summary_values(self):
        data = datadog_export.payload("demo/store", report(1), 345)
        dashboard = json.loads(
            Path(__file__).with_name("datadog-dashboard.json").read_text()
        )
        queries = [
            w["definition"]["requests"][0]["queries"][0]["query"]
            for w in dashboard["widgets"]
        ]
        self.assertEqual(8, len(data["series"]))
        for item in data["series"]:
            self.assertTrue(any(item["metric"] + "{" in q for q in queries))
            self.assertEqual(
                ["repo:demo/store", "app_path:apps/web", "coverage_unit:lines"],
                item["tags"],
            )
            self.assertIsInstance(item["points"][0]["value"], (int, float))
        for key in ("render1", "page.ts", report(1)["revision"]):
            self.assertNotIn(key, json.dumps(data))
        with self.assertRaises(ValueError):
            datadog_export.submit("invalid.example", data)
        event = self.archive / "event.json"
        event.write_text(json.dumps({"repository": REPO}))
        env = {"GITHUB_EVENT_PATH": str(event), "GITHUB_EVENT_NAME": "pull_request"}
        with self.assertRaises(ValueError):
            datadog_export.check_push("demo/store", report(1), env)

    def test_archive_redirect_drops_authorization(self):
        with patch("github_actions.http.client.HTTPSConnection") as connection:
            first, second = Mock(), Mock()
            connection.side_effect = [first, second]
            response = first.getresponse.return_value
            response.status = 302
            response.getheader.return_value = "https://download.example/archive?sig=abc"
            second.getresponse.return_value.status = 200
            second.getresponse.return_value.read.return_value = b"zip"
            self.assertEqual(
                b"zip", github_actions.request("api.github.com", "/1/zip", "inert")
            )
            self.assertNotIn("Authorization", second.request.call_args.args[-1])

    def test_bad_paths_and_inconsistent_metrics_fail_validation(self):
        for app in ("../web", "/web", "apps/../web", 'web"}'):
            with self.assertRaises(ValueError):
                samples("org/service", report(2, app), 123)
        with self.assertRaises(ValueError):
            samples("org/service", {**report(2), "max_cyclomatic": 22}, 123)
