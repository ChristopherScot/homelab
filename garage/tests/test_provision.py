"""Exercise the issuer and Vault handoff without cluster credentials."""

import json
import sys
import unittest
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

BOOTSTRAP = Path(__file__).resolve().parents[2] / "bootstrap"
sys.path.insert(0, str(BOOTSTRAP))
import provision

SECRET = "one-time-secret-sentinel"
POLICY = (BOOTSTRAP / "garage-vault-policy.hcl").read_text()


class ProvisionTests(unittest.TestCase):
    def setUp(self):
        self.target = provision.GarageWebUI(("kubectl", "--context", "test"), 0)
        self.target.identity = lambda token: self.tokens[0] if token == SECRET else None
        self.policy = "\n".join(POLICY.splitlines()[:2])
        self.role = {
            "bound_service_account_names": ["external-secrets-sa"],
            "bound_service_account_namespaces": ["garage"],
            "token_policies": ["garage"],
        }
        self.version = 0
        self.tokens = []
        self.writes = []
        self.fault = None
        stub = patch.object(provision.subprocess, "run", self.cli)
        stub.start()
        self.addCleanup(stub.stop)

    def cli(self, args, *, input, **kwargs):
        self.assertNotIn(SECRET, " ".join(args))

        def reply(data):
            return CompletedProcess(args, 0, json.dumps(data), "")

        if args[:3] == ("vault", "read", "-format=json"):
            path = args[-1]
            if path == "auth/kubernetes/role/garage":
                return reply({"data": self.role})
            if path == "sys/policies/acl/garage":
                return reply({"data": {"policy": self.policy}})
            self.assertEqual(path, "kv/data/garage/webui-admin-token")
            if self.fault == "denied":
                return CompletedProcess(args, 2, "", "permission denied")
            if self.version == 0:
                return CompletedProcess(args, 2, "", f"No value found at {path}\n")
            return reply({"data": {"metadata": {"version": self.version}, "data": self.data}})
        if args == (*self.target.command, "json-api", "ListAdminTokens"):
            return reply(self.tokens)
        if args == ("vault", "token", "capabilities", "-format=json", "kv/data/garage/webui-admin-token"):
            if self.fault == "policy-change":
                self.policy += '\npath "kv/data/other" { capabilities = ["read"] }'
            return reply(["create"] if self.fault == "no-update" else ["create", "update"])

        self.writes.append(args)
        if args == ("vault", "policy", "write", "garage", "-"):
            self.policy = input
        elif args[:3] == ("vault", "kv", "put"):
            self.assertEqual(args[3:5], (f"-cas={self.version}", "kv/garage/webui-admin-token"))
            if self.fault == "race" or (self.fault == "storage" and self.version):
                return CompletedProcess(args, 2, "", "error echoing input " + input)
            if args[-1] == "pending=garage-webui":
                self.data = {"pending": self.target.name}
            else:
                self.assertEqual(args[-1], "token=-")
                self.assertEqual(input, SECRET)
                self.data = {"token": input}
            self.version += 1
        elif args[:-1] == (*self.target.command, "json-api", "CreateAdminToken"):
            self.assertEqual(self.data, {"pending": self.target.name})
            self.tokens.append(dict(json.loads(args[-1]), id="a" * 24, expired=False))
            return reply({"secretToken": SECRET})
        elif args[:-2] == (*self.target.command, "admin-token", "set", "--scope"):
            self.assertEqual(args[-1], self.tokens[0]["id"])
            self.tokens[0]["scope"] = args[-2].split(",")
        else:
            self.fail(f"unexpected command {args}")
        return reply({})

    def reconcile(self, apply=True, recover=None):
        provision.provision(self.target, POLICY, apply, recover)

    def test_first_apply_repeat_and_verified_scope_repair(self):
        self.reconcile()
        self.assertEqual(self.policy, POLICY)
        self.assertEqual(self.data, {"token": SECRET})
        self.writes.clear()
        self.reconcile(apply=False)
        self.reconcile()
        self.assertEqual(self.writes, [])
        self.tokens[0]["scope"] = ["*"]
        with self.assertRaisesRegex(provision.Failure, "scope"):
            self.reconcile(apply=False)
        self.reconcile()
        self.assertEqual(self.tokens[0]["scope"], list(self.target.scope))
        self.assertEqual(len(self.writes), 1)
        self.assertEqual(self.version, 2)

    def test_preflight_fails_closed(self):
        self.fault = "denied"
        with self.assertRaises(provision.Failure):
            self.reconcile()
        self.fault = "no-update"
        with self.assertRaisesRegex(provision.Failure, "permissions"):
            self.reconcile()
        self.fault = None
        self.role["bound_service_account_namespaces"] = ["*"]
        with self.assertRaisesRegex(provision.Failure, "role"):
            self.reconcile()
        self.role["bound_service_account_namespaces"] = ["garage"]
        self.fault = "policy-change"
        with self.assertRaisesRegex(provision.Failure, "policy"):
            self.reconcile()
        self.assertEqual(self.writes, [])

    def test_cas_conflict_stops_before_issuance(self):
        self.fault = "race"
        with self.assertRaises(provision.Failure):
            self.reconcile()
        self.assertEqual(self.tokens, [])

    def test_failed_storage_does_not_disclose_or_remint_an_orphan(self):
        self.fault = "storage"
        with self.assertRaisesRegex(provision.Failure, "orphan") as e:
            self.reconcile()
        self.assertNotIn(SECRET, str(e.exception))
        self.fault = None
        self.writes.clear()
        with self.assertRaisesRegex(provision.Failure, self.tokens[0]["id"]):
            self.reconcile()
        self.assertEqual(self.writes, [])
        self.tokens.clear()  # operator revoked the orphan
        with self.assertRaises(provision.Failure):
            self.reconcile(recover=2)
        self.reconcile(recover=1)
        self.assertEqual(self.version, 3)

    def test_mismatch_and_duplicate_names_never_change_permissions(self):
        self.reconcile()
        self.tokens[0]["scope"] = ["*"]
        self.data = {"token": "wrong"}
        self.writes.clear()
        with self.assertRaisesRegex(provision.Failure, "does not match"):
            self.reconcile()
        self.tokens *= 2
        with self.assertRaisesRegex(provision.Failure, "Duplicate"):
            self.reconcile()
        self.assertEqual(self.writes, [])


if __name__ == "__main__":
    unittest.main()
