"""Exercise the issuer and Vault handoff without cluster credentials."""

import json
import subprocess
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
        self.target.reconcile_token(apply, recover)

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


class BucketKeyTests(unittest.TestCase):
    def setUp(self):
        # This declaration is not Kaneo's. If the mechanism still uses a Kaneo value, these tests fail.
        self.target = provision.GarageBucketKey(
            name="paperless-archive", bucket="paperless-archive", vault_path="paperless/s3-archive",
            garage_key="paperless", permissions={"read": True, "write": True, "owner": False},
        )
        self.garage = provision.GarageApi(("kubectl", "--context", "test"))
        self.saved = None
        self.keys = []
        self.grants = []
        self.bucket = None
        self.writes = []

    def cli(self, *args, stdin="", **kwargs):
        if args[0] == "vault":
            version = self.saved["metadata"]["version"] if self.saved else 0
            self.assertEqual(args, ("vault", "kv", "put", f"-cas={version}", f"kv/{self.target.vault_path}", "-"))
            self.saved = {"data": json.loads(stdin), "metadata": {"version": version + 1}}
            self.writes.append("publish" if "secret-access-key" in self.saved["data"] else "reserve")
            return ""
        self.assertEqual(args[:-2], self.garage.command)
        self.assertEqual(args[-1], "-")
        op, payload = args[-2], json.loads(stdin)
        if op == "ListKeys":
            return json.dumps(self.keys)
        if op == "ListBuckets":
            return json.dumps([self.bucket] if self.bucket else [])
        if op == "GetBucketInfo":
            return json.dumps(self.bucket)
        if op == "GetKeyInfo":
            return json.dumps(dict(self.key, buckets=self.grants))
        self.writes.append(op)
        if op == "ImportKey":
            pair = self.saved["data"]
            self.assertEqual(payload["secretAccessKey"], pair.get("pending-secret") or pair["secret-access-key"])
            self.key = dict(payload, permissions={"createBucket": False}, expired=False)
            self.keys.append({"name": payload["name"], "id": payload["accessKeyId"]})
        elif op == "CreateBucket":
            self.bucket = {"id": "bucket", "globalAliases": [payload["globalAlias"]], "websiteAccess": False, "keys": []}
            return json.dumps(self.bucket)
        elif op == "AllowBucketKey":
            self.assertEqual(payload["accessKeyId"], self.saved["data"]["access-key-id"])
            self.grants.append({"id": payload["bucketId"], "permissions": payload["permissions"]})
        else:
            self.fail(op)
        return "{}"

    def reconcile(self, apply=True):
        with patch.object(provision, "run", self.cli), patch.object(provision, "read", lambda *a, **kw: self.saved):
            self.target.reconcile(self.garage, apply)

    def test_provision_retry_and_rebuild_preserve_one_scoped_key(self):
        self.reconcile()
        self.assertEqual(self.writes, ["reserve", "ImportKey", "CreateBucket", "AllowBucketKey", "publish"])
        self.assertEqual(self.grants, [{"id": "bucket", "permissions": {"read": True, "write": True, "owner": False}}])
        self.writes.clear()
        self.reconcile(False)
        self.reconcile()
        self.assertEqual(self.writes, [])
        self.keys.clear()
        self.grants.clear()
        self.reconcile()
        self.assertEqual(self.writes, ["ImportKey", "AllowBucketKey"])

    def test_interrupted_setup_only_publishes_after_verified_retry(self):
        call = self.garage.call

        def interrupted(op, **data):
            if op == "CreateBucket":
                raise provision.Failure("interrupted")
            return call(op, **data)

        with patch.object(self.garage, "call", interrupted), self.assertRaisesRegex(provision.Failure, "interrupted"):
            self.reconcile()
        self.assertNotIn("secret-access-key", self.saved["data"])
        with self.assertRaisesRegex(provision.Failure, "pending"):
            self.reconcile(False)
        self.writes.clear()
        self.reconcile()
        self.assertEqual(self.writes, ["CreateBucket", "AllowBucketKey", "publish"])
        self.assertEqual(self.saved["data"]["secret-access-key"], self.key["secretAccessKey"])

    def test_import_failure_names_operation_without_revealing_input(self):
        error = self.assertRaisesRegex(provision.Failure, "Garage ImportKey failed")
        with patch.object(provision, "run", side_effect=provision.Failure(SECRET)), error as failure:
            self.garage.call("ImportKey", secretAccessKey=SECRET)
        self.assertNotIn(SECRET, str(failure.exception))

    def test_rejects_shared_bucket_and_excess_permissions(self):
        self.reconcile()
        self.writes.clear()
        self.bucket["keys"] = [{"accessKeyId": "another-key"}]
        with self.assertRaises(provision.Failure):
            self.reconcile()
        self.assertEqual(self.writes, [])
        self.bucket["keys"].clear()
        self.reconcile()
        self.grants[0]["permissions"]["owner"] = True
        self.writes.clear()
        with self.assertRaises(provision.Failure):
            self.reconcile()
        self.assertEqual(self.writes, [])


class CommandLineTests(unittest.TestCase):
    def test_only_a_target_that_accepts_recovery_takes_recover_version(self):
        command = [sys.executable, str(BOOTSTRAP / "provision.py"), "kaneo-uploads", "--apply", "--recover-version", "1"]
        result = subprocess.run(command, capture_output=True, text=True, timeout=30, check=False)
        self.assertEqual(result.returncode, 2)
        self.assertIn("--recover-version", result.stderr)


if __name__ == "__main__":
    unittest.main()
