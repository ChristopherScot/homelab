"""Import successful default-branch reports and keep a private JSON archive."""

import argparse
import http.client
import json
import os
import subprocess
import sys
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

import github_actions as actions
from metrics import app_path, samples, validate_repo

IMPORT_ERRORS = (
    OSError,
    http.client.HTTPException,
    subprocess.CalledProcessError,
    RuntimeError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
    zipfile.BadZipFile,
    OverflowError,
)


def publish(url, repo, report, measured, text):
    # A restored archive can contain a different run for an occupied second.
    selector = f'code_quality_report_timestamp_seconds{{repo="{repo}",app="{app_path(report)}"}}'
    query = urlencode({"query": f"last_over_time({selector}[30d])", "nocache": 1})
    with urlopen(url.rstrip("/") + "/api/v1/query?" + query, timeout=30) as response:
        existing = json.load(response)["data"]["result"]
    if any(
        row["metric"].get("run") == report["run_id"]
        or float(row["value"][1]) == measured
        for row in existing
    ):
        return False
    request = Request(
        url.rstrip("/") + "/api/v1/import/prometheus",
        data=text.encode(),
        headers={"Content-Type": "text/plain"},
    )
    with urlopen(request, timeout=30) as response:
        if response.status != 204:
            raise RuntimeError(f"Import returned HTTP {response.status}")
    return True


def save(directory, artifact, report, started):
    app = directory / ("app-" + quote(app_path(report), safe=""))
    app.mkdir(parents=True, exist_ok=True)
    measured = int(datetime.fromisoformat(started).timestamp())
    path = app / f"{measured}-{artifact['id']}.json"
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(report, separators=(",", ":")) + "\n")
    temp.replace(path)


def history(directory, cutoff):
    """Retain the last successful report and any reports awaiting delivery."""
    seen = set()
    for app in directory.glob("app-*"):
        latest = True
        for path in sorted(app.glob("*.json"), reverse=True):
            measured, artifact = map(int, path.stem.split("-"))
            sent = path.with_suffix(".sent")
            skipped = path.with_suffix(".skipped")
            if measured < cutoff and (
                skipped.exists() or (not latest and sent.exists())
            ):
                path.unlink()
                sent.unlink(missing_ok=True)
                skipped.unlink(missing_ok=True)
                continue
            if sent.exists():
                latest = False
            seen.add(artifact)
    return seen


def pending(directory, repo):
    for app in sorted(directory.glob("app-*")):
        by_second = {}
        for path in app.glob("*.json"):
            if path.with_suffix(".skipped").exists():
                continue
            measured = int(path.stem.split("-")[0])
            by_second.setdefault(measured, []).append(path)
        for measured, paths in sorted(by_second.items()):
            unreported = [p for p in paths if not p.with_suffix(".sent").exists()]
            if len(unreported) < len(paths):
                # Keep the point already published for this app and second.
                for other in unreported:
                    other.with_suffix(".skipped").touch()
                continue
            # GitHub timestamps have one-second precision. Resolve simultaneous pushes by run ID.
            records = [(p, json.loads(p.read_text())) for p in paths]
            path, report = max(
                records,
                key=lambda item: (int(item[1]["run_id"]), int(item[1]["run_attempt"])),
            )
            for other, _ in records:
                if other != path:
                    other.with_suffix(".skipped").touch()
            yield path, report, measured, samples(repo, report, measured)


def collect(get, repo, archive, send, now, retain_days=None):
    name = repo["full_name"]
    validate_repo(name)
    directory = archive / name
    cutoff = (now - timedelta(days=retain_days)).timestamp() if retain_days else 0
    seen = history(directory, cutoff)
    since = (now - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    errors = 0
    saved = 0
    sent = 0
    for artifact, started in actions.candidates(get, repo, seen, since):
        try:
            save(directory, artifact, actions.download(get, name, artifact), started)
            saved += 1
        except IMPORT_ERRORS as error:
            # Avoid printing signed URLs, tokens or the contents of a malformed report.
            print(
                f"{name} artifact {artifact['id']} failed ({type(error).__name__})",
                file=sys.stderr,
            )
            errors += 1
    if send:
        for path, report, measured, text in pending(directory, name):
            if send(name, report, measured, text):
                sent += 1
            path.with_suffix(".sent").touch()
    print(f"{name} saved {saved}, sent {sent}, errors {errors}")
    return errors


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    auth = parser.add_mutually_exclusive_group(required=True)
    auth.add_argument("--repo", help="Read one owner/repo using the local GitHub CLI.")
    auth.add_argument(
        "--installation",
        type=Path,
        help="Read repositories available to this GitHub App installation.",
    )
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument(
        "--personal-account",
        help="Limit the installation to public and private repositories owned by this user.",
    )
    parser.add_argument(
        "--public-repos-only",
        action="store_true",
        help="Exclude private and internal repositories from a shared metrics store.",
    )
    parser.add_argument(
        "--victoria-url",
        help="Omit to download reports without uploading measurements.",
    )
    parser.add_argument(
        "--retain-days",
        type=int,
        help="Rotate completed reports after this many days. Keep at least 30.",
    )
    args = parser.parse_args()
    if args.personal_account is not None and not args.installation:
        parser.error("--personal-account requires --installation")
    if args.retain_days is not None and args.retain_days < 30:
        parser.error("Keep at least 30 days of history")
    os.umask(0o077)
    if args.repo:

        def get(path):
            return subprocess.check_output(
                ["gh", "api", "--hostname", "github.com", path]
            )
    else:
        token = actions.installation_token(args.installation)

        def get(path):
            return actions.request("api.github.com", path, token)

    def send(repo, report, measured, text):
        return publish(args.victoria_url, repo, report, measured, text)

    errors = 0
    now = datetime.now(UTC)
    for repo in actions.repositories(
        get, args.repo, personal_account=args.personal_account
    ):
        if args.public_repos_only and repo.get("visibility") != "public":
            continue
        try:
            errors += collect(
                get,
                repo,
                args.archive,
                send if args.victoria_url else None,
                now,
                args.retain_days,
            )
        except IMPORT_ERRORS as error:
            print(
                f"{repo['full_name']} failed ({type(error).__name__})", file=sys.stderr
            )
            errors += 1
    return int(errors > 0)


if __name__ == "__main__":
    sys.exit(main())
