#!/usr/bin/env bash
set -uo pipefail
fail=0
here="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
rendered=$(kubectl kustomize "$here") || { echo "FAIL: verdaccio does not render"; exit 1; }
deploy() { printf '%s\n' "$rendered" | yq "select(.kind == \"Deployment\" and .metadata.name == \"verdaccio\") | $1" -; }

[ "$(deploy '.spec.template.spec.enableServiceLinks')" = false ] || {
  echo "FAIL: enableServiceLinks must be false: the Service named verdaccio injects"
  echo "      VERDACCIO_PORT=tcp://<ip>:4873, which the image reads as its listen address"
  fail=1; }

[ "$(printf '%s\n' "$rendered" | yq 'select(.kind == "ConfigMap") | .data["config.yaml"]' - | yq '.store["aws-s3-storage"].dynamoTableName' -)" = none ] || {
  echo "FAIL: dynamoTableName must be none, or the plugin refuses to load and Verdaccio"
  echo "      silently falls back to local disk"
  fail=1; }

[ "$(deploy '.spec.template.spec.initContainers[] | select(.name == "seed-registry-db") | .name')" = seed-registry-db ] || {
  echo "FAIL: the seed-registry-db init container is gone; the plugin crashes on a fresh bucket without it"
  fail=1; }

[ "$fail" -eq 0 ] && echo "PASS - no service-link env, S3 registry database selected, registry database seeded before start"
exit "$fail"
