#!/usr/bin/env bash
set -uo pipefail
fail=0
here="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
rendered=$(kubectl kustomize "$here") || { echo "FAIL: athens does not render"; exit 1; }
deploy() { printf '%s\n' "$rendered" | yq "select(.kind == \"Deployment\" and .metadata.name == \"athens\") | $1" -; }
env_of() { deploy ".spec.template.spec.containers[] | select(.name == \"athens\") | .env[] | select(.name == \"$1\") | .value"; }

[ "$(deploy '.spec.template.spec.enableServiceLinks')" = false ] || {
  echo "FAIL: enableServiceLinks must be false: the Service named athens injects"
  echo "      ATHENS_PORT=tcp://<ip>:3000, which Athens reads as its listen port"
  fail=1; }

for kv in ATHENS_STORAGE_TYPE=s3 ATHENS_S3_BUCKET_NAME=go-modules AWS_REGION=garage AWS_FORCE_PATH_STYLE=true; do
  [ "$(env_of "${kv%%=*}")" = "${kv#*=}" ] || {
    echo "FAIL: ${kv%%=*} must be ${kv#*=}"
    fail=1; }
done

case "$(env_of AWS_ENDPOINT)" in
  http://garage.garage.svc.cluster.local:3900) ;;
  *) echo "FAIL: AWS_ENDPOINT must point at Garage; Athens does not read the AWS_ENDPOINT_URL the shared S3 secret carries"; fail=1 ;;
esac

[ "$fail" -eq 0 ] && echo "PASS - no service-link env, S3 storage on Garage with path-style addressing"
exit "$fail"
