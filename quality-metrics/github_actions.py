"""Read quality reports from GitHub Actions. Never execute files from an artifact."""

import base64
import hashlib
import http.client
import io
import json
import re
import subprocess
import time
import zipfile
from urllib.parse import urlencode, urlsplit

from metrics import validate, validate_repo

MAX_ARCHIVE = 8 * 1024 * 1024
MAX_REPORT = 24 * 1024 * 1024


def request(host, path, token=None, body=None):
    headers = {"User-Agent": "quality-metrics"}
    if token:
        headers["Authorization"] = "Bearer " + token
        headers["Accept"] = "application/vnd.github+json"
    conn = http.client.HTTPSConnection(host, timeout=30)
    try:
        conn.request("POST" if body else "GET", path, body, headers)
        response = conn.getresponse()
        if response.status == 302 and token and path.endswith("/zip"):
            # The signed download URL needs no GitHub credentials.
            url = urlsplit(response.getheader("Location"))
            if url.scheme != "https" or not url.hostname or url.port not in (443, None):
                raise ValueError("Unexpected download redirect")
            return request(url.hostname, url.path + "?" + url.query)
        if response.status not in (200, 201):
            raise RuntimeError(f"GitHub request returned HTTP {response.status}")
        data = response.read(MAX_ARCHIVE + 1)
        if len(data) > MAX_ARCHIVE:
            raise ValueError("Oversize GitHub response")
        return data
    finally:
        conn.close()


def installation_token(directory):
    def encode(value):
        return base64.urlsafe_b64encode(value).rstrip(b"=")

    app = (directory / "app_id").read_text().strip()
    installation = int((directory / "installation_id").read_text())
    now = int(time.time())
    claims = {"iss": app, "iat": now - 60, "exp": now + 300}
    message = (
        encode(b'{"alg":"RS256","typ":"JWT"}')
        + b"."
        + encode(json.dumps(claims).encode())
    )
    signature = subprocess.check_output(
        ["openssl", "dgst", "-sha256", "-sign", directory / "private_key"],
        input=message,
    )
    jwt = (message + b"." + encode(signature)).decode()
    response = request(
        "api.github.com",
        f"/app/installations/{installation}/access_tokens",
        jwt,
        b'{"permissions":{"actions":"read"}}',
    )
    return json.loads(response)["token"]


def pages(get, path, key, since=None):
    separator = "&" if "?" in path else "?"
    page = 1
    while True:
        response = json.loads(get(f"{path}{separator}per_page=100&page={page}"))
        yield from response[key]
        if page * 100 >= response["total_count"] or not response[key]:
            break
        if since and all(item["created_at"] < since for item in response[key]):
            break
        page += 1


def repositories(get, repo=None, *, personal_account=None):
    if repo:
        validate_repo(repo)
        yield json.loads(get(f"/repos/{repo}"))
        return
    for item in pages(get, "/installation/repositories", "repositories"):
        if item["archived"] or item["disabled"]:
            continue
        if item["fork"] and personal_account is None:
            continue
        if personal_account is not None:
            owner = item.get("owner") or {}
            if (
                owner.get("type") != "User"
                or item["full_name"].partition("/")[0].casefold()
                != personal_account.casefold()
                or item.get("visibility") not in ("public", "private")
            ):
                continue
        yield item


def candidates(get, repo, seen, since):
    name = repo["full_name"]
    validate_repo(name)
    path = f"/repos/{name}/actions"
    newest = {}
    for artifact in pages(get, path + "/artifacts", "artifacts", since):
        source = artifact.get("workflow_run") or {}
        match = re.fullmatch(
            r"quality-([A-Za-z0-9._-]+)-([1-9][0-9]*)", artifact["name"]
        )
        if (
            not match
            or artifact["created_at"] < since
            or source.get("repository_id") != repo["id"]
            or source.get("head_repository_id") != repo["id"]
            or source.get("head_branch") != repo["default_branch"]
        ):
            continue
        # Retrying only a failed release leaves the earlier test artifact in place.
        key = (source["id"], match[1])
        attempt = int(match[2])
        if key not in newest or attempt > newest[key][0]:
            newest[key] = attempt, artifact

    waiting = {}
    for (run_id, _), (attempt, artifact) in newest.items():
        if artifact["id"] not in seen and not artifact["expired"]:
            waiting.setdefault(run_id, []).append((attempt, artifact))
    if not waiting:
        return
    query = urlencode(
        {
            "branch": repo["default_branch"],
            "event": "push",
            "status": "success",
            "created": ">=" + since,
        }
    )
    for run in pages(get, f"{path}/runs?{query}", "workflow_runs"):
        if (
            run["id"] not in waiting
            or run["event"] != "push"
            or run["status"] != "completed"
            or run["conclusion"] != "success"
            or run["head_branch"] != repo["default_branch"]
            or run["repository"]["id"] != repo["id"]
            or (run.get("head_repository") or {}).get("id") != repo["id"]
        ):
            continue
        for attempt, artifact in waiting.pop(run["id"]):
            if (
                attempt <= run["run_attempt"]
                and run["head_sha"] == artifact["workflow_run"]["head_sha"]
            ):
                yield artifact, run["created_at"]
        if not waiting:
            break


def download(get, repo, artifact):
    if not 0 < artifact["size_in_bytes"] <= MAX_ARCHIVE:
        raise ValueError("Invalid archive size")
    data = get(f"/repos/{repo}/actions/artifacts/{artifact['id']}/zip")
    if len(data) > MAX_ARCHIVE:
        raise ValueError("Oversize archive")
    if (
        artifact.get("digest")
        and artifact["digest"] != "sha256:" + hashlib.sha256(data).hexdigest()
    ):
        raise ValueError("Archive digest mismatch")
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        if archive.namelist().count("metrics.json") != 1:
            raise ValueError("Expected one metrics.json at the archive root")
        if archive.getinfo("metrics.json").file_size > MAX_REPORT:
            raise ValueError("Oversize metrics.json")
        report = json.loads(archive.read("metrics.json"))
    validate(report)
    run = artifact["workflow_run"]
    if (
        report["run_id"] != str(run["id"])
        or report["revision"] != run["head_sha"]
        or report["run_attempt"] != artifact["name"].rsplit("-", 1)[1]
    ):
        raise ValueError("Report does not match its workflow run")
    return report
