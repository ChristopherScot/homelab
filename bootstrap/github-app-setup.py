#!/usr/bin/env python3
"""Create the quality pod's GitHub App and store its private key in Vault.

Run once, on a machine with a browser and a `vault login` session:

    bootstrap/github-app-setup.py [--name NAME] [--vault-path claude-pods/quality-go-app]

It uses GitHub's app-manifest flow. A local page posts the manifest to
GitHub; you review it and click Create; GitHub redirects back here with a
one-time code, which this script exchanges for the app's credentials. The
private key goes straight into `vault kv put` on stdin. Nothing secret is
printed: only the app's id, slug and the link to install it.

Install the app on "All repositories" afterwards. The pod finds the repos it
works on through the installation.
"""

from __future__ import annotations

import argparse
import html
import http.server
import json
import secrets
import shutil
import subprocess
import sys
import urllib.parse
import urllib.request
import webbrowser

PERMISSIONS = {"contents": "write", "pull_requests": "write", "metadata": "read"}


def manifest(name: str, redirect: str) -> dict:
    return {
        "name": name,
        "url": "https://github.com/ChristopherScot/homelab/tree/main/quality-go-pod",
        "description": "Nightly detector-driven quality PRs from the homelab quality pod.",
        "public": False,
        "redirect_url": redirect,
        "hook_attributes": {"url": "https://example.invalid/unused", "active": False},
        "default_permissions": PERMISSIONS,
        "default_events": [],
    }


def convert(code: str) -> dict:
    request = urllib.request.Request(
        f"https://api.github.com/app-manifests/{urllib.parse.quote(code)}/conversions",
        method="POST", headers={"Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def store(vault: str, path: str, app: dict) -> None:
    subprocess.run(
        [vault, "kv", "put", f"kv/{path}", f"app_id={app['id']}", f"slug={app['slug']}",
         "private_key=-"],
        input=app["pem"].encode(), check=True, stdout=subprocess.DEVNULL)


def main() -> int:
    p = argparse.ArgumentParser(description="Create the quality pod's GitHub App and store its key in Vault.")
    p.add_argument("--name", default="ChristopherScot Quality")
    p.add_argument("--vault-path", default="claude-pods/quality-go-app")
    p.add_argument("--port", type=int, default=0, help="0 picks a free port")
    args = p.parse_args()

    vault = shutil.which("vault") or "/opt/homebrew/bin/vault"
    probe = subprocess.run([vault, "token", "lookup"], capture_output=True)
    if probe.returncode != 0:
        print("Vault is unreachable or not logged in: check `vault status`, then "
              "`vault login -method=userpass`.", file=sys.stderr)
        return 1

    state = secrets.token_urlsafe(24)
    page: dict = {}
    result: dict = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002 - the base class's name
            pass

        def reply(self, status: int, body: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body.encode())

        def do_GET(self):
            url = urllib.parse.urlparse(self.path)
            if url.path == "/":
                return self.reply(200, page["form"])
            if url.path != "/callback":
                return self.reply(404, "not found")
            query = urllib.parse.parse_qs(url.query)
            if query.get("state", [""])[0] != state or "code" not in query:
                result["error"] = "the callback did not carry this run's state; ignoring it"
                return self.reply(400, result["error"])
            try:
                app = convert(query["code"][0])
            except Exception as exc:  # noqa: BLE001 - reported to the person running this
                result["error"] = f"{type(exc).__name__}: {exc}"
                return self.reply(500, "Setup failed; see the terminal.")
            try:
                store(vault, args.vault_path, app)
            except Exception as exc:  # noqa: BLE001
                result["error"] = (
                    f"created app {app['slug']} (id {app['id']}) but could not store its key: "
                    f"{type(exc).__name__}. GitHub shows a key only once, so generate a new private "
                    f"key in the app's settings and store it with `vault kv put kv/{args.vault_path} "
                    f"app_id={app['id']} slug={app['slug']} private_key=@<file>`, then delete the file.")
                return self.reply(500, "The app was created but its key was not stored; see the terminal.")
            result.update(id=app["id"], slug=app["slug"])
            self.reply(200, f"<p>Created <b>{html.escape(app['slug'])}</b> and stored its key in Vault. "
                            f'<a href="https://github.com/apps/{html.escape(app["slug"])}/installations/new">'
                            "Install it on All repositories</a>, then close this tab.</p>")

    server =http.server.HTTPServer(("127.0.0.1", args.port), Handler)
    base = f"http://127.0.0.1:{server.server_address[1]}"
    page["form"] = (
        f'<form id="f" method="post" action="https://github.com/settings/apps/new?state={state}">'
        f'<input type="hidden" name="manifest" '
        f'value="{html.escape(json.dumps(manifest(args.name, f"{base}/callback")))}">'
        '</form><p>Sending you to GitHub to create the app...</p>'
        '<script>document.getElementById("f").submit()</script>')
    print(f"Opening {base}/ - review the app on GitHub and click Create.")
    webbrowser.open(f"{base}/")
    while not result:
        server.handle_request()
    server.server_close()

    if "error" in result:
        print(f"FAILED: {result['error']}", file=sys.stderr)
        return 1
    print(f"created app {result['slug']} (id {result['id']}); key stored at kv/{args.vault_path}")
    print(f"install it on All repositories: https://github.com/apps/{result['slug']}/installations/new")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
