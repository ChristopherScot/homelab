"""The GitHub token broker hands out tokens only for eligible repos, and never logs them."""

import contextlib
import http.client
import http.server
import importlib.util
import io
import json
import os
import socket
import tempfile
import threading
from pathlib import Path

HERE = Path(__file__).parent
PROTECTED = {"o/protected", "o/another", "o/flaky"}
FLAKY_LEFT = {"o/flaky": 2}


class FakeGitHub(http.server.BaseHTTPRequestHandler):
    def log_message(self, format, *args):  # noqa: A002
        pass

    def do_GET(self):
        repo = self.path.removeprefix("/repos/").removesuffix("/rules/branches/main")
        if FLAKY_LEFT.get(repo, 0) > 0 or repo == "o/broken":
            FLAKY_LEFT[repo] = FLAKY_LEFT.get(repo, 0) - 1
            self.send_response(503)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        rules = [{"type": "pull_request"}] if repo in PROTECTED else [{"type": "deletion"}]
        body = json.dumps(rules).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


api = http.server.HTTPServer(("127.0.0.1", 0), FakeGitHub)
threading.Thread(target=api.serve_forever, daemon=True).start()

tmp = Path(tempfile.mkdtemp())
tool = tmp / "github-app-token"
tool.write_text("#!/usr/bin/env bash\n"
                'case $2 in token) echo "secret-token-for-$3" ;;'
                ' repos) printf "o/protected\\no/open\\no/excluded\\no/another\\no/broken\\n" ;; esac\n')
tool.chmod(0o755)
os.environ.update(GITHUB_API=f"http://127.0.0.1:{api.server_address[1]}", GITHUB_APP_TOKEN_TOOL=str(tool),
                  BROKER_RETRY_DELAY_S="0")

spec = importlib.util.spec_from_file_location("broker", HERE / "github-token-broker.py")
assert spec and spec.loader
broker_mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(broker_mod)
broker = broker_mod.Broker(str(tmp / "app"), {"o/excluded"})

assert broker.token("o/protected") == "secret-token-for-o/protected"
assert broker.token("o/flaky") == "secret-token-for-o/flaky", "a transient 5xx on the ruleset check is retried"
for repo, why in (("o/open", "no ruleset"), ("o/excluded", "excluded"), ("O/Excluded", "excluded"),
                  ("../etc", "not a repository"), ("o/..", "not a repository"),
                  ("o/x?y", "not a repository"), ("o/x/../y", "not a repository")):
    try:
        broker.token(repo)
        raise AssertionError(f"{repo} got a token")
    except broker_mod.Refused as refused:
        assert why in str(refused), (repo, refused)

logs = io.StringIO()
with contextlib.redirect_stderr(logs):
    eligible, skipped = broker.repos("Go")
    assert eligible == ["o/another", "o/protected"], \
        "only repos that are not excluded and whose main requires a PR, sorted; one repo's error skips only it"
    assert {r for r, _ in skipped} == {"o/open", "o/excluded", "o/broken"}

sock = str(tmp / "broker.sock")
server = broker_mod.UnixServer(sock, broker_mod.handler_for(broker))
threading.Thread(target=server.serve_forever, daemon=True).start()


def get(path):
    conn = http.client.HTTPConnection("broker")
    conn.sock = socket.socket(socket.AF_UNIX)
    conn.sock.connect(sock)
    conn.request("GET", path)
    response = conn.getresponse()
    return response.status, response.read().decode()


with contextlib.redirect_stderr(logs):
    assert get("/token?repo=o%2Fprotected") == (200, "secret-token-for-o/protected")
    status, body = get("/token?repo=o%2Fopen")
    assert status == 403 and "ruleset" in body
    status, body = get("/repos?language=Go")
    assert status == 200 and body.startswith("o/another\no/protected\n#"), body
    assert "# skipped o/open: main in o/open has no ruleset" in body and "# skipped o/broken: HTTPError" in body, \
        "every skipped repo comes back with its reason, so the night's log can show it"
    assert get("/nope")[0] == 404
assert "secret-token" not in logs.getvalue(), "tokens never reach the broker's log"
print("test_broker: tokens only for eligible repos, never logged")
