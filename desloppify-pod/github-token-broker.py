#!/usr/bin/env python3
"""Hands GitHub App installation tokens to the quality pod on a unix socket.

Runs as a sidecar with the App's private key mounted; the container the agent
runs in never has the key. It can only ask for a token here, and only for a
repository that is not excluded and whose main branch has a ruleset requiring
a pull request - the same reach the old per-repo PAT had.

    GET /token?repo=owner/name    a one-hour token scoped to that one repo
    GET /repos?language=Go        eligible repos in that language, sorted

Environment: GITHUB_APP_DIR (app_id, private_key), BROKER_SOCKET,
DESLOP_QUALITY_EXCLUDE (space-separated owner/name), GITHUB_API.
"""

from __future__ import annotations

import http.server
import json
import os
import re
import socketserver
import subprocess
import sys
import urllib.parse
import urllib.request

API = os.environ.get("GITHUB_API", "https://api.github.com")
TOOL = os.environ.get("GITHUB_APP_TOKEN_TOOL", "/usr/local/bin/github-app-token")
REPO_NAME = re.compile(r"^[A-Za-z0-9-]+/(?!\.\.?$)[A-Za-z0-9_.-]+$")


class Refused(Exception):
    pass


class Broker:
    def __init__(self, app_dir: str, exclude: set[str]):
        self.app_dir = app_dir
        self.exclude = {e.lower() for e in exclude}

    def _tool(self, *args: str) -> str:
        proc = subprocess.run([TOOL, self.app_dir, *args], capture_output=True, text=True, timeout=180)
        if proc.returncode != 0:
            raise RuntimeError(f"github-app-token {args[0]} failed: {proc.stderr.strip()[-300:]}")
        return proc.stdout.strip()

    @staticmethod
    def _requires_pr(repo: str, token: str) -> bool:
        request = urllib.request.Request(
            f"{API}/repos/{repo}/rules/branches/main",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"})
        with urllib.request.urlopen(request, timeout=30) as response:
            return any(rule.get("type") == "pull_request" for rule in json.load(response))

    def token(self, repo: str) -> str:
        if not REPO_NAME.match(repo):
            raise Refused(f"not a repository name: {repo!r}")
        if repo.lower() in self.exclude:
            raise Refused(f"{repo} is excluded")
        token = self._tool("token", repo)
        if not self._requires_pr(repo, token):
            raise Refused(f"main in {repo} has no ruleset requiring a pull request")
        return token

    def repos(self, language: str) -> list[str]:
        eligible = []
        for repo in sorted(self._tool("repos", language).split()):
            try:
                self.token(repo)
            except Refused as why:
                print(f"broker: skipping {repo}: {why}", file=sys.stderr)
                continue
            eligible.append(repo)
        return eligible


def handler_for(broker: Broker):
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            pass

        def address_string(self) -> str:
            return "unix"

        def reply(self, status: int, body: str) -> None:
            data = body.encode()
            self.send_response(status)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            url = urllib.parse.urlparse(self.path)
            query = urllib.parse.parse_qs(url.query)
            try:
                if url.path == "/token":
                    return self.reply(200, broker.token(query.get("repo", [""])[0]))
                if url.path == "/repos":
                    return self.reply(200, "".join(f"{r}\n" for r in broker.repos(query.get("language", ["Go"])[0])))
                return self.reply(404, "unknown path\n")
            except Refused as why:
                print(f"broker: refused: {why}", file=sys.stderr)
                return self.reply(403, f"{why}\n")
            except Exception as exc:  # noqa: BLE001 - reported to the caller without the token
                print(f"broker: error: {type(exc).__name__}: {exc}", file=sys.stderr)
                return self.reply(502, f"{type(exc).__name__}\n")

    return Handler


class UnixServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True


def serve(socket_path: str, broker: Broker) -> None:
    if os.path.exists(socket_path):
        os.unlink(socket_path)
    with UnixServer(socket_path, handler_for(broker)) as server:
        os.chmod(socket_path, 0o660)
        print(f"broker: listening on {socket_path}", file=sys.stderr)
        server.serve_forever()


if __name__ == "__main__":
    serve(os.environ.get("BROKER_SOCKET", "/run/github-broker/broker.sock"),
          Broker(os.environ.get("GITHUB_APP_DIR", "/run/secrets/github-app"),
                 set(os.environ.get("DESLOP_QUALITY_EXCLUDE", "").split())))
