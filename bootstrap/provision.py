#!/usr/bin/env python3
"""Preview an application's credential request, verify it or explicitly apply it.

Run on a trusted checkout with the homelab kubectl context and a Vault login.
Both connections go through that context. Never give CI an operator token.
"""

import argparse
import http.client
import json
import os
import re
import secrets
import select
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import ClassVar


class Failure(Exception):
    """Safe to display. Never include captured output or a secret here."""


def run(*command, stdin="", missing=None):
    result = subprocess.run(command, input=stdin, capture_output=True, text=True, timeout=30, check=False)
    if result.returncode == 0:
        return result.stdout
    if missing and result.returncode == 2 and result.stderr.strip() == f"No value found at {missing}":
        return None
    if command[:2] == ("vault", "kv"):
        raise Failure("Vault write failed. Check permissions and run --check for a concurrent change.")
    raise Failure(f"{command[0]} {command[1]} failed. Check connectivity and permissions.")


@contextmanager
def forward(kubectl, namespace, resource, port):
    # kubectl chooses and binds a free local port. Keep the bearer token out of
    # the Kubernetes exec request, command arguments and temporary files.
    with subprocess.Popen(
        [*kubectl, "-n", namespace, "port-forward", "--address=127.0.0.1", resource, f":{port}"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
    ) as process:
        try:
            ready, _, _ = select.select([process.stdout], [], [], 15)
            match = ready and re.match(r"Forwarding from 127\.0\.0\.1:(\d+) -> ", process.stdout.readline())
            if not match:
                raise Failure(f"Could not forward {namespace}/{resource} port {port}.")
            yield int(match[1])
        finally:
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()


class GarageWebUI:
    name = "garage-webui"
    namespace = policy = "garage"
    vault_path = "garage/webui-admin-token"
    field = "token"
    # Calls used by khairul169/garage-webui:1.1.0. Token management would
    # let the console grant itself every permission.
    scope = (
        "ListBuckets", "GetBucketInfo", "CreateBucket", "UpdateBucket", "DeleteBucket",
        "AddBucketAlias", "RemoveBucketAlias", "AllowBucketKey", "DenyBucketKey",
        "ListKeys", "GetKeyInfo", "CreateKey", "ImportKey", "DeleteKey",
        "GetClusterStatus", "GetClusterHealth", "GetNodeInfo", "GetClusterLayout",
        "UpdateClusterLayout", "ApplyClusterLayout", "RevertClusterLayout", "ConnectClusterNodes",
    )
    endpoint = (namespace, "pod/garage-node-0", 3903)

    @classmethod
    def policy_text(cls):
        return Path(__file__).with_name(f"{cls.policy}-vault-policy.hcl").read_text()

    @classmethod
    def preview(cls):
        return {
            "name": cls.name, "namespace": cls.namespace, "policy": cls.policy,
            "grants": cls.policy_text().splitlines(), "key": cls.vault_path, "field": cls.field, "scope": cls.scope,
        }

    @classmethod
    def execute(cls, kubectl, args):
        with forward(kubectl, *cls.endpoint) as admin:
            provision(cls(kubectl, admin), cls.policy_text(), args.apply, args.recover_version)
        print(f"Verified {cls.name} identity, scope, Vault policy and kv/{cls.vault_path}.")

    def __init__(self, kubectl, port):
        self.port = port
        self.command = (*kubectl, "-n", self.namespace, "exec", "garage-node-0", "--", "/garage")

    def lookup(self):
        tokens = json.loads(run(*self.command, "json-api", "ListAdminTokens"))
        if not isinstance(tokens, list):
            raise Failure("Unexpected Garage token list.")
        matches = [t["id"] for t in tokens if t["name"] == self.name]
        if len(matches) > 1:
            raise Failure("Duplicate Garage token names. Resolve by ID before retrying.")
        if matches and not re.fullmatch("[0-9a-f]{24}", matches[0]):
            raise Failure("Unexpected Garage token ID.")
        return matches[0] if matches else None

    def mint(self):
        request = json.dumps({"name": self.name, "scope": self.scope})
        result = json.loads(run(*self.command, "json-api", "CreateAdminToken", request))
        return result["secretToken"]

    def identity(self, token):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            connection.request("GET", "/v2/GetCurrentAdminTokenInfo",
                               headers={"Authorization": "Bearer " + token})
            response = connection.getresponse()
            if response.status == 403:
                return None
            if response.status != 200:
                raise Failure("Unable to verify the credential against Garage.")
            return json.load(response)
        finally:
            connection.close()

    def verify(self, token, token_id, apply):
        identity = self.identity(token)
        if (not identity or identity["id"] != token_id or identity["name"] != self.name
                or identity["expired"]):
            raise Failure("The Vault token does not match the active Garage token.")
        if set(identity["scope"]) != set(self.scope):
            if not apply:
                raise Failure("Garage scope differs from the declaration.")
            run(*self.command, "admin-token", "set", "--scope", ",".join(self.scope), token_id)
            self.verify(token, token_id, False)


class KaneoUploads:
    """Reserve access-key-id and pending-secret in Vault before import.

    Only after checking the grant do we publish secret-access-key in place
    of pending-secret. kaneo/externalsecret.yaml waits for that final pair.
    """

    name = "kaneo-uploads"
    bucket = "kaneo-uploads"
    vault_path = "kaneo/s3-uploads"
    key_name = "kaneo"
    id_field = "access-key-id"
    secret_field = "secret-access-key"
    permissions: ClassVar = {"read": True, "write": True, "owner": False}

    @classmethod
    def preview(cls):
        return {
            "bucket": cls.bucket, "key": cls.vault_path, "user": cls.key_name,
            "fields": [cls.id_field, cls.secret_field], "permissions": cls.permissions,
        }

    @classmethod
    def execute(cls, kubectl, args):
        cls(kubectl).provision(args.apply)
        print(f"Verified Garage key {cls.key_name}, permissions on {cls.bucket} and kv/{cls.vault_path}.")

    def __init__(self, kubectl):
        self.command = (*kubectl, "-n", "garage", "exec", "-i", "garage-node-0", "--", "/garage", "json-api")

    def garage(self, operation, **data):
        # Even the import payload travels on stdin, outside the exec URL and argv.
        try:
            return json.loads(run(*self.command, operation, "-", stdin=json.dumps(data)))
        except (Failure, ValueError, subprocess.SubprocessError):
            raise Failure(f"Garage {operation} failed. Check Garage access and the Kaneo recovery notes.") from None

    def store(self, pair, version):
        run("vault", "kv", "put", f"-cas={version}", f"kv/{self.vault_path}", "-", stdin=json.dumps(pair))
        saved = read(f"kv/data/{self.vault_path}")
        if saved["data"] != pair:
            raise Failure("Kaneo credential readback failed.")
        return saved

    def provision(self, apply):
        stored = read(f"kv/data/{self.vault_path}", optional=True)
        key_ids = [k["id"] for k in self.garage("ListKeys") if k["name"] == self.key_name]
        buckets = [b for b in self.garage("ListBuckets") if self.bucket in b["globalAliases"]]
        bucket = None
        if buckets:
            bucket = self.garage("GetBucketInfo", globalAlias=self.bucket)
            if (bucket["globalAliases"] != [self.bucket] or bucket["websiteAccess"]
                    or any(k["accessKeyId"] not in key_ids for k in bucket["keys"])):
                raise Failure("Kaneo bucket has unexpected access. Review it before provisioning.")
        if not stored:
            if not apply or key_ids:
                raise Failure("Missing Kaneo credentials in Vault. Check for an existing Garage key.")
            # Reserve the pair once. ESO needs both final names to enable uploads.
            stored = self.store({self.id_field: "GK" + secrets.token_hex(12),
                                 "pending-secret": secrets.token_hex(32)}, 0)
        pair = stored["data"]
        pending = set(pair) == {self.id_field, "pending-secret"}
        if pending and not apply:
            raise Failure("Kaneo setup is pending. Run --apply to resume.")
        if not pending and set(pair) != {self.id_field, self.secret_field}:
            raise Failure("Unexpected Kaneo data in Vault.")
        kid = pair[self.id_field]
        secret = pair["pending-secret" if pending else self.secret_field]
        if not re.fullmatch(r"GK[0-9a-f]{24}", kid) or not re.fullmatch(r"[0-9a-f]{64}", secret):
            raise Failure("Invalid Kaneo credentials in Vault.")
        if key_ids and key_ids != [kid]:
            raise Failure("Unexpected or duplicate Kaneo key in Garage.")
        if not key_ids:
            if not apply:
                raise Failure("No Kaneo key in Garage.")
            self.garage("ImportKey", name=self.key_name, accessKeyId=kid, secretAccessKey=secret)
        info = self.garage("GetKeyInfo", id=kid, showSecretKey=True)
        if (info["name"] != self.key_name or info["secretAccessKey"] != secret or info["expired"]
                or info["permissions"]["createBucket"]):
            raise Failure("Kaneo key identity or permissions differ from the declaration.")
        grants = info["buckets"]
        if not bucket:
            if not apply or grants:
                raise Failure("No dedicated kaneo-uploads bucket.")
            bucket = self.garage("CreateBucket", globalAlias=self.bucket)
        if not grants and apply:
            self.garage("AllowBucketKey", bucketId=bucket["id"], accessKeyId=kid, permissions=self.permissions)
            grants = self.garage("GetKeyInfo", id=kid)["buckets"]
        if len(grants) != 1 or grants[0]["id"] != bucket["id"] or grants[0]["permissions"] != self.permissions:
            raise Failure("Kaneo needs read and write on kaneo-uploads only.")
        if pending:
            self.store({self.id_field: kid, self.secret_field: secret}, stored["metadata"]["version"])


TARGETS = {t.name: t for t in (GarageWebUI, KaneoUploads)}


def read(path, optional=False):
    result = run("vault", "read", "-format=json", path, missing=path if optional else None)
    if result is None:
        return None
    data = json.loads(result)["data"]
    if not isinstance(data, dict) or not data:
        raise Failure("Unexpected Vault response.")
    return data


def policy_needs_update(target, policy, apply):
    # This is an existing SecretStore. Never rebind its role or replace a
    # policy with unrelated grants just to onboard a new credential.
    role = read(f"auth/kubernetes/role/{target.policy}")
    if (role["bound_service_account_names"] != ["external-secrets-sa"]
            or role["bound_service_account_namespaces"] != [target.namespace]
            or role.get("bound_service_account_namespace_selector")
            or role["token_policies"] != [target.policy]):
        raise Failure("Unexpected Vault role binding. Review it before provisioning.")
    current = read(f"sys/policies/acl/{target.policy}")["policy"].strip()
    if current == policy.strip():
        return False
    if not apply or not set(current.splitlines()).issubset(policy.splitlines()):
        raise Failure("Vault policy differs. Review the existing grants and the proposed policy.")
    return True


def provision(target, policy, apply, recover_version):
    path = f"kv/data/{target.vault_path}"
    stored = read(path, optional=True)
    data = (stored["data"] or {}) if stored else {}
    version = stored["metadata"]["version"] if stored else 0
    token_id = target.lookup()
    if token_id:
        if recover_version is not None:
            raise Failure("Refusing recovery while a matching Garage token exists.")
        if not data.get(target.field):
            raise Failure(f"Garage token {token_id} has no stored secret. Check for an interrupted "
                          "run and revoke only a confirmed orphan before recovery.")
    elif not apply or recover_version != (version if stored else None):
        raise Failure(f"No matching Garage token. Vault version {version}. Check for a rebuild "
                      "or interrupted provisioning before recovery.")
    elif data and data != {"pending": target.name}:
        if set(data) != {target.field} or target.identity(data[target.field]) is not None:
            raise Failure("Refusing to replace an active credential or unexpected Vault data.")

    if token_id:
        # Check the binding before any scope repair. An unchanged grant is
        # the common case and needs no policy write.
        update = policy_needs_update(target, policy, apply)
        target.verify(data[target.field], token_id, apply)
        if not update:
            return
    else:
        # A create-only token can reserve a version but cannot finish the handoff.
        caps = json.loads(run("vault", "token", "capabilities", "-format=json", path))
        required = {"update"} if stored else {"create", "update"}
        if "root" not in caps and not required.issubset(caps):
            raise Failure("Insufficient Vault permissions to reserve and store the credential.")
    # Vault ACLs lack KV's compare-and-set. Re-read immediately before
    # replacing the policy to avoid losing edits during earlier checks.
    if policy_needs_update(target, policy, apply):
        run("vault", "policy", "write", target.policy, "-", stdin=policy)
        policy_needs_update(target, policy, False)
    if token_id:
        return

    # Garage permits duplicate names and returns a token only once. Claim a
    # KV version *before* issuance. A competing operator cannot mint as well.
    run("vault", "kv", "put", f"-cas={version}", f"kv/{target.vault_path}", f"pending={target.name}")
    try:
        token = target.mint()
        run("vault", "kv", "put", f"-cas={version + 1}", f"kv/{target.vault_path}",
            f"{target.field}=-", stdin=token)
    except (Failure, ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError, KeyboardInterrupt):
        raise Failure("Issuance or storage failed. A token may be orphaned. Run --check before "
                      "retrying. Never mint a second token by hand.") from None
    saved = read(path)
    if saved["data"][target.field] != token:
        raise Failure("Vault readback differs from the issued token.")
    target.verify(token, target.lookup(), False)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("target", choices=TARGETS)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="approve and apply this request")
    mode.add_argument("--check", action="store_true", help="verify the live credential without changes")
    parser.add_argument("--recover-version", type=int, help="replace a reviewed stale KV version after a rebuild")
    args = parser.parse_args()
    if args.recover_version is not None and (not args.apply or args.recover_version < 1):
        parser.error("--recover-version requires --apply and a positive version")
    target = TARGETS[args.target]
    if args.recover_version is not None and target is not GarageWebUI:
        parser.error("--recover-version is only for garage-webui")
    if not (args.apply or args.check):
        print(json.dumps(target.preview(), indent=2))
        return
    # Pin all forwards and issuer calls even if another shell changes context.
    context = run("kubectl", "config", "current-context").strip()
    if not context:
        raise Failure("Select the homelab Kubernetes context before provisioning.")
    kubectl = ("kubectl", "--context", context)
    with forward(kubectl, "default", "service/vault", 8200) as vault:
        for override in ("VAULT_AGENT_ADDR", "VAULT_PROXY_ADDR", "VAULT_HTTP_PROXY"):
            os.environ.pop(override, None)
        os.environ["VAULT_ADDR"] = f"http://127.0.0.1:{vault}"
        target.execute(kubectl, args)


if __name__ == "__main__":
    try:
        main()
    except Failure as exc:
        sys.exit(str(exc))
    except (OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError, http.client.HTTPException):
        sys.exit("Could not verify provisioning. Check kubectl, Vault login and service responses.")
