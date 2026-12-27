"""Send app summaries to the Datadog account of the repository that runs CI."""

import argparse
import http.client
import json
import os
import re
import time
from pathlib import Path

from metrics import app_path, summary, validate, validate_repo

SITES = {
    "datadoghq.com",
    "us3.datadoghq.com",
    "us5.datadoghq.com",
    "datadoghq.eu",
    "ap1.datadoghq.com",
    "ap2.datadoghq.com",
    "uk1.datadoghq.com",
}


def payload(repo, report, timestamp):
    validate_repo(repo)
    validate(report)
    # Metric tags fold to lowercase. Keep App and app distinct.
    app = re.sub(r"[A-Z_@ ()]", lambda m: f"_{ord(m.group()):02x}", app_path(report))
    if len(app) > 190:
        raise ValueError("The encoded application path exceeds the tag limit")
    tags = [
        f"repo:{repo.lower()}",
        f"app_path:{app}",
        "coverage_unit:" + report["coverage"]["unit"],
    ]
    return {
        "series": [
            {
                "metric": "code_quality." + name,
                "type": 3,
                "tags": tags,
                "points": [{"timestamp": timestamp, "value": value}],
            }
            for name, value in summary(report).items()
        ]
    }


def check_push(repo, report, env):
    event = json.loads(Path(env["GITHUB_EVENT_PATH"]).read_text())
    repository = event["repository"]
    if (
        env["GITHUB_EVENT_NAME"] != "push"
        or env["GITHUB_REF"] != "refs/heads/" + repository["default_branch"]
        or repository["full_name"] != repo
        or env["GITHUB_REPOSITORY"] != repo
        or report["revision"] != env["GITHUB_SHA"]
        or report["run_id"] != env["GITHUB_RUN_ID"]
        or report["run_attempt"] != env["GITHUB_RUN_ATTEMPT"]
    ):
        raise ValueError("Expected this run's report from a default-branch push")


def submit(site, data):
    if site not in SITES:
        raise ValueError("Unknown Datadog site")
    connection = http.client.HTTPSConnection("api." + site, timeout=15)
    try:
        connection.request(
            "POST",
            "/api/v2/series",
            json.dumps(data, allow_nan=False),
            {
                "DD-API-KEY": os.environ["DD_API_KEY"],
                "Content-Type": "application/json",
            },
        )
        response = connection.getresponse()
        if response.status != 202 or json.load(response).get("errors"):
            raise RuntimeError(f"Datadog rejected the metrics (HTTP {response.status})")
    finally:
        connection.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    parser.add_argument("--repo", required=True)
    parser.add_argument(
        "--send",
        action="store_true",
        help="Submit from a trusted GitHub push job. The default prints the payload.",
    )
    args = parser.parse_args()
    report = json.loads(args.report.read_text())
    data = payload(args.repo, report, int(time.time()))
    if args.send:
        check_push(args.repo, report, os.environ)
        submit(os.environ["DD_SITE"], data)
    else:
        print(json.dumps(data, indent=2))
