import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[2] / "bootstrap/garage-init.sh"
MOCK = r'''#!/usr/bin/env python3
import base64, json, os, sys
from pathlib import Path
p = Path(os.environ["MOCK_STATE"])
s = json.loads(p.read_text())
a = sys.argv[1:]
fault = os.environ.get("MOCK_FAULT", "")
def save(): p.write_text(json.dumps(s))
def out(value):
    print(json.dumps(value) if isinstance(value, (dict, list)) else value)
    save()
    sys.exit(0)
def fail(message="transport unavailable"):
    print(message, file=sys.stderr)
    save()
    sys.exit(1)
if a[0] == "get":
    kind = a[1]
    if kind == "sts": out("3")
    if kind == "pod": out("host-" + a[4][-1])
    if kind == "pvc": out("1Gi")
    if kind == "secret":
        if fault == "secret": fail("Forbidden")
        if fault in ("missing-secret", "external"): out("")
        name = a[4]
        if name == "garage-webui-admin-token":
            if fault == "token-unprojected": out("")
            out({"data": {"API_ADMIN_KEY": base64.b64encode(b"projected").decode()}})
        key = ("worker" if name.endswith("reference") else "npm" if name.endswith("npm-cache")
               else "go" if name.endswith("go-modules") else "seed")
        out({"data": {"AWS_ACCESS_KEY_ID": base64.b64encode(("GK-"+key).encode()).decode(),
                      "AWS_SECRET_ACCESS_KEY": base64.b64encode(b"private-test-sentinel").decode()}})
    if kind == "externalsecret":
        if fault == "external": fail("Forbidden")
        out("externalsecret/pending")
    fail("unexpected get: " + repr(a))
if a[0] != "exec": fail("unexpected command: " + repr(a))
a = a[a.index("/garage")+1:]
# Do not record secret arguments, even in this test fixture.
s["calls"].append(a[:2])
if a[0] == "json-api":
    api = a[1]
    if api == "GetClusterStatus":
        s["status_calls"] += 1
        if fault == "membership" and s["status_calls"] == 3: fail()
        out({"nodes": [{"id": str(i), "hostname": "garage-node-"+str(i), "isUp": True} for i in range(3)]})
    if api == "GetClusterLayout": out({"roles": s["roles"], "stagedRoleChanges": s["staged"]})
    if api == "ListBuckets":
        if fault == "buckets": fail()
        out([{"globalAliases": [b]} for b in s["buckets"]])
    if api == "ListKeys":
        if fault == "keys": fail()
        keys = [{"id": k["id"], "name": n} for n,k in s["keys"].items()]
        if fault == "duplicate": keys = [{"id": "a", "name": "claude-worker"}, {"id": "b", "name": "claude-worker"}]
        out(keys)
    if api == "ListAdminTokens": out([{"name": t["name"], "scope": t["scope"]} for t in s["tokens"]])
if a[:2] == ["admin-token", "create"]:
    s["tokens"].append({"name": a[-1], "scope": a[a.index("--scope")+1].split(",")})
    out("minted-admin-token-sentinel")
if a[:2] == ["admin-token", "set"]:
    token = next((t for t in s["tokens"] if t["name"] == a[-1]), None)
    if token is None: fail("missing token")
    token["scope"] = a[a.index("--scope")+1].split(","); out("")
if a[:2] == ["layout", "assign"]:
    s["staged"].append({"id": a[-1]}); out("")
if a[:2] == ["layout", "show"]: out("garage layout apply --version 1")
if a[:2] == ["layout", "apply"]:
    if fault == "apply": fail()
    s["roles"] = s["staged"]; s["staged"] = []; out("")
if a[:2] == ["bucket", "create"]: s["buckets"].append(a[2]); out("")
if a[0] == "bucket" and a[1] in ("deny", "allow"):
    s["grants"].append(" ".join(x for x in a[1:] if x != "--key")); out("")
if a[:2] == ["key", "import"]:
    if fault == "import":
        print(a[-1]); fail("server echoed " + a[-1])
    s["keys"][a[4]] = {"id": a[5], "secret": a[6]}; out("")
if a[:2] == ["key", "create"]:
    s["keys"][a[2]] = {"id": "minted", "secret": "minted-sentinel"}; out("")
if a[:2] == ["key", "info"]:
    if fault == "key-info": fail()
    key = next((v for n,v in s["keys"].items() if n == a[2] or v["id"] == a[2]), None)
    if key is None: fail("missing key")
    out("Key ID: " + key["id"] + "\nSecret key: " + key["secret"])
fail("unexpected garage command: " + repr(a[:2]))
'''


class BootstrapTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name)
        self.state = self.directory / "state.json"
        self.state.write_text(json.dumps(dict(roles=[], staged=[], keys={}, buckets=[],
                                             grants=[], tokens=[], calls=[], status_calls=0)))
        kubectl = self.directory / "kubectl"
        kubectl.write_text(MOCK)
        kubectl.chmod(0o755)

    def run_script(self, fault="", mint=False):
        env = {k: v for k, v in os.environ.items() if not k.startswith("GARAGE_")}
        env.update(PATH=str(self.directory)+os.pathsep+env["PATH"],
                   MOCK_STATE=str(self.state), MOCK_FAULT=fault)
        if mint:
            env.update(GARAGE_KEY_RO_SECRET="", GARAGE_KEY_RW_SECRET="", GARAGE_KEY_NPM_SECRET="", GARAGE_KEY_GO_SECRET="")
        result = subprocess.run(["bash", str(SCRIPT)], env=env, text=True,
                                capture_output=True, timeout=15)
        self.assertNotIn("private-test-sentinel", result.stdout + result.stderr)
        return result

    def test_import_and_rerun(self):
        first = self.run_script()
        self.assertEqual(first.returncode, 0, first.stderr)
        again = self.run_script()
        self.assertEqual(again.returncode, 0, again.stderr)
        state = json.loads(self.state.read_text())
        self.assertEqual(len(state["keys"]), 4)
        self.assertEqual(state["keys"]["verdaccio"]["id"], "GK-npm")
        self.assertEqual(state["keys"]["athens"]["id"], "GK-go")
        self.assertEqual(sorted(state["buckets"]), ["claude-reference", "go-modules", "npm-cache"])
        self.assertEqual(state["calls"].count(["layout", "apply"]), 1)
        self.assertEqual(state["calls"].count(["key", "import"]), 4)
        self.assertIn("allow --read --write npm-cache verdaccio", state["grants"])
        self.assertIn("allow --read --write go-modules athens", state["grants"])
        self.assertFalse([g for g in state["grants"] if "athens" in g and "go-modules" not in g],
                         "the Go module cache key must only be granted its own bucket")
        self.assertFalse([g for g in state["grants"] if "verdaccio" in g and "claude-reference" in g],
                         "the npm cache key must not be granted the reference bucket")
        # The UI's admin token: minted once, shown once, never re-minted.
        self.assertEqual([t["name"] for t in state["tokens"]], ["garage-webui"])
        self.assertEqual(state["calls"].count(["admin-token", "create"]), 1)
        self.assertIn("minted-admin-token-sentinel", first.stdout)
        self.assertNotIn("minted-admin-token-sentinel", again.stdout)

    def test_admin_token_scope_is_narrowed_back(self):
        # What the scope may contain is manifests.sh's check; this one is
        # that a re-run restores the declared list after it was widened.
        self.assertEqual(self.run_script().returncode, 0)
        state = json.loads(self.state.read_text())
        declared = state["tokens"][0]["scope"]
        self.assertIn("ListBuckets", declared)
        state["tokens"][0]["scope"] = ["*"]
        self.state.write_text(json.dumps(state))
        self.assertEqual(self.run_script().returncode, 0)
        self.assertEqual(json.loads(self.state.read_text())["tokens"][0]["scope"], declared)

    def test_token_garage_holds_but_nothing_projects_is_fatal(self):
        self.assertEqual(self.run_script().returncode, 0)
        result = self.run_script("token-unprojected")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not projected", result.stderr)
        # Reported, not papered over: no second token is minted.
        self.assertEqual(json.loads(self.state.read_text())["calls"].count(["admin-token", "create"]), 1)

    def test_resume_failed_apply(self):
        self.assertNotEqual(self.run_script("apply").returncode, 0)
        self.assertEqual(len(json.loads(self.state.read_text())["staged"]), 3)
        resumed = self.run_script()
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        state = json.loads(self.state.read_text())
        self.assertEqual(len(state["roles"]), 3)
        self.assertEqual(state["staged"], [])
        self.assertEqual(state["calls"].count(["layout", "assign"]), 3)

    def test_failed_membership_snapshot_never_assigns(self):
        self.assertNotEqual(self.run_script("membership").returncode, 0)
        self.assertNotIn(["layout", "assign"], json.loads(self.state.read_text())["calls"])

    def test_staged_lost_node_is_not_applied(self):
        state = json.loads(self.state.read_text())
        state["staged"] = [{"id": "orphaned-old-node", "zone": "lost-host", "capacity": 1073741824}]
        self.state.write_text(json.dumps(state))
        result = self.run_script()
        self.assertNotEqual(result.returncode, 0)
        state = json.loads(self.state.read_text())
        self.assertNotIn(["layout", "apply"], state["calls"])
        self.assertNotIn(["layout", "assign"], state["calls"])

    def test_failures_do_not_create_credentials(self):
        for fault in ("buckets", "keys", "duplicate", "secret", "missing-secret", "external", "import"):
            with self.subTest(fault=fault):
                result = self.run_script(fault)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                state = json.loads(self.state.read_text())
                self.assertEqual(state["keys"], {})
                self.assertNotIn(["key", "create"], state["calls"])
                self.assertNotIn(["admin-token", "create"], state["calls"])

    def test_existing_secret_lookup_failure_is_fatal(self):
        self.assertEqual(self.run_script().returncode, 0)
        self.assertNotEqual(self.run_script("key-info").returncode, 0)

    def test_explicit_mint(self):
        result = self.run_script(mint=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(json.loads(self.state.read_text())["keys"]), 4)
        self.assertIn("minted-sentinel", result.stdout)

    def test_mint_only_the_key_vault_has_never_held(self):
        envs = {k: v for k, v in os.environ.items() if not k.startswith("GARAGE_")}
        envs.update(PATH=str(self.directory)+os.pathsep+envs["PATH"],
                    MOCK_STATE=str(self.state), MOCK_FAULT="", GARAGE_KEY_GO_SECRET="")
        result = subprocess.run(["bash", str(SCRIPT)], env=envs, text=True,
                                capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        state = json.loads(self.state.read_text())
        self.assertEqual(state["keys"]["claude-worker"]["id"], "GK-worker")
        self.assertEqual(state["keys"]["verdaccio"]["id"], "GK-npm")
        self.assertEqual(state["keys"]["athens"]["id"], "minted")
        self.assertEqual(state["calls"].count(["key", "import"]), 3)


if __name__ == "__main__":
    unittest.main()
