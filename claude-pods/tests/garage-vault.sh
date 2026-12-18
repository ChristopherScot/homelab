#!/usr/bin/env bash
# The targeted handoff must not rewrite unrelated apps or grant Vault writes.
set -euo pipefail
root=$(cd "$(dirname "$0")/../.." && pwd)
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
mkdir -p "$tmp/bin" "$tmp/policies"
cat > "$tmp/bin/vault" <<'STUB'
#!/usr/bin/env bash
set -euo pipefail
printf '%s\n' "$*" >> "$GARAGE_VAULT_CALLS"
case "$1 $2" in
  'policy write') cat > "$GARAGE_VAULT_POLICIES/$3" ;;
  'write auth/kubernetes/role/garage'|'write auth/kubernetes/role/claude-pods'|'write auth/kubernetes/role/verdaccio'|'write auth/kubernetes/role/athens'|'write auth/kubernetes/role/kaneo') ;;
  *) echo "Unexpected Vault operation" >&2; exit 1 ;;
esac
STUB
chmod +x "$tmp/bin/vault"
export GARAGE_VAULT_CALLS="$tmp/calls" GARAGE_VAULT_POLICIES="$tmp/policies"
export VAULT_TOKEN=fixture VAULT_ADDR=http://vault.invalid
export PATH="$tmp/bin:$PATH"
bash "$root/bootstrap/vault-policies.sh" --garage-only
[ "$(wc -l < "$tmp/calls" | tr -d ' ')" = 10 ]
grep -qF 'bound_service_account_namespaces=garage policies=garage ttl=1h' "$tmp/calls"
grep -qF 'bound_service_account_namespaces=claude-pods policies=claude-pods ttl=1h' "$tmp/calls"
grep -qF 'bound_service_account_namespaces=verdaccio policies=verdaccio ttl=1h' "$tmp/calls"
grep -qF 'bound_service_account_namespaces=athens policies=athens ttl=1h' "$tmp/calls"
grep -qF 'bound_service_account_namespaces=kaneo policies=kaneo ttl=1h' "$tmp/calls"
grep -qF 'bound_service_account_names=external-secrets-sa' "$tmp/calls"
grep -qF 'kv/data/garage/rpc' "$tmp/policies/garage"
if grep -qF 's3-' "$tmp/policies/garage"; then exit 1; fi
for path in 'kv/data/claude-pods/*' 'kv/metadata/claude-pods/*' 'kv/data/garage/s3-reference' 'kv/data/garage/s3-seed'; do
  grep -qF "$path" "$tmp/policies/claude-pods"
done
if grep -qF 'garage/*' "$tmp/policies/claude-pods"; then exit 1; fi
if grep -qF 'garage/rpc' "$tmp/policies/claude-pods"; then exit 1; fi
[ "$(grep -c 'path ' "$tmp/policies/verdaccio")" = 1 ]
grep -qF 'kv/data/garage/s3-npm-cache' "$tmp/policies/verdaccio"
[ "$(grep -c 'path ' "$tmp/policies/athens")" = 1 ]
grep -qF 'kv/data/garage/s3-go-modules' "$tmp/policies/athens"
# Kaneo keeps its own tree and gains exactly one Garage path; the kv v2
# metadata path is kv/metadata/<app>, not a "metadata" key under data.
[ "$(grep -c 'path ' "$tmp/policies/kaneo")" = 3 ]
for path in 'kv/data/kaneo/*' 'kv/metadata/kaneo/*' 'kv/data/garage/s3-kaneo-uploads'; do
  grep -qF "$path" "$tmp/policies/kaneo"
done
if grep -qF 'kv/data/kaneo/metadata' "$tmp/policies/kaneo"; then exit 1; fi
if grep -qF 'garage/*' "$tmp/policies/kaneo"; then exit 1; fi
# One key, one reader: every S3 key path is granted to exactly one policy.
for path in $(grep -ho 'kv/data/garage/s3-[a-z0-9-]*' "$tmp/policies/"* | sort -u); do
  [ "$(grep -lF "\"$path\"" "$tmp/policies/"* | wc -l | tr -d ' ')" = 1 ] || { echo "FAIL: $path readable by more than one role" >&2; exit 1; }
done
if grep -Eq '"(create|update|delete|sudo)"' "$tmp/policies/"*; then exit 1; fi
: > "$tmp/calls"
if bash "$root/bootstrap/vault-policies.sh" --unknown > /dev/null 2>&1; then
  echo 'FAIL: unknown scope must be refused' >&2; exit 1
fi
[ ! -s "$tmp/calls" ]
echo 'PASS: Garage handoff touches only its own bound roles and read-only policies'
