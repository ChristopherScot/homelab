#!/usr/bin/env bash
# Verify the worker's Kubernetes identity in a disposable, single-node cluster.
set -euo pipefail
root=$(git rev-parse --show-toplevel)
sha=$(git -C "$root" rev-parse HEAD)
out=${1:-worker-job-evidence.json}
tmp=$(mktemp -d)
name="worker-verify-$(basename "$tmp" | tr '[:upper:].' '[:lower:]-')"
image="docker.io/library/claude-task-verify:${sha}"
export KUBECONFIG="$tmp/kubeconfig"
cleanup() {
  kind delete cluster --name "$name" >/dev/null
  rm -rf "$tmp"
}
trap cleanup EXIT

# CI prebuilds the same checkout with its existing BuildKit cache.
if [[ ${WORKER_VERIFY_PREBUILT:-0} != 1 ]]; then
  docker build --platform linux/amd64 --label "org.opencontainers.image.revision=$sha" \
    -t "$image" -f "$root/claude-pods/task/Dockerfile" "$root/claude-pods"
fi
[[ $(docker inspect -f '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$image") == "$sha" ]]
kind create cluster --name "$name" --kubeconfig "$KUBECONFIG" --wait 120s
kind load docker-image --name "$name" "$image"
node="$name-control-plane"
digest=$(docker exec "$node" ctr -n k8s.io images ls | awk -v ref="$image" '$1==ref {print $3}')
[[ $digest =~ ^sha256:[0-9a-f]{64}$ ]]
ref="${image%:*}@$digest"
# The CRI must resolve the production-style digest locally without a registry.
if ! docker exec "$node" crictl inspecti "$ref" >/dev/null 2>&1; then
  docker exec "$node" ctr -n k8s.io images tag "$image" "$ref"
fi
kubectl create namespace claude-pods
kubectl -n claude-pods create serviceaccount claude-session
for secret in garage-s3-reference claude-git-creds; do
  kubectl -n claude-pods create secret generic "$secret" --from-literal=test=fixture
done
"$root/claude-pods/worker/run-job.sh" --render "$ref" test credential-check Example/fixture VERIFY > "$tmp/job.yaml"
# Exercise Pod admission, where Kubernetes injects service-account volumes.
admit() {
  yq '.spec.template | .kind = "Pod" | .apiVersion = "v1" | .metadata.name = "credential-check" | .metadata.namespace = "claude-pods"' "$1" |
    kubectl create --dry-run=server -f - -o json
}
credential_mounts() {
  jq -e '
    .spec as $p |
    [$p.volumes[] | select(any(.projected.sources[]?; has("serviceAccountToken"))) | .name] as $tokens |
    all($p.initContainers[].volumeMounts[]?; .name as $name | ($tokens|index($name)) == null) and
    any($p.containers[] | select(.name=="worker") | .volumeMounts[];
        .name as $name | ($tokens|index($name)) != null and .readOnly and .mountPath=="/var/run/secrets/kubernetes.io/serviceaccount")' >/dev/null
}
admit "$tmp/job.yaml" > "$tmp/pod.json"
credential_mounts < "$tmp/pod.json"
yq '.spec.template.spec.automountServiceAccountToken = true' "$tmp/job.yaml" > "$tmp/regression.yaml"
admit "$tmp/regression.yaml" > "$tmp/regression.json"
if credential_mounts < "$tmp/regression.json"; then
  echo "credential check accepted the previous pod-wide mount" >&2
  exit 1
fi
# Use the rendered mounts unchanged and probe them from the actual containers.
yq '.spec.template.spec.initContainers[0].command = ["sh","-ec","test ! -e /var/run/secrets/kubernetes.io/serviceaccount/token"] |
    .spec.template.spec.initContainers[0].args = [] |
    .spec.template.spec.containers[0].command = ["sh","-ec","cd /var/run/secrets/kubernetes.io/serviceaccount && test -s token && test -s ca.crt && test \"$(cat namespace)\" = claude-pods"] |
    .spec.template.spec.containers[0].args = []' "$tmp/job.yaml" | kubectl create -f -
if ! kubectl -n claude-pods wait --for=condition=complete job/kaneo-test-verify --timeout=240s; then
  kubectl -n claude-pods describe pods -l job-name=kaneo-test-verify >&2
  exit 1
fi
jq -n --arg repository "${GITHUB_REPOSITORY:-$(git remote get-url origin | sed -E 's#.*github.com[:/]##;s#\.git$##')}" \
  --arg headSHA "$sha" --arg imageDigest "$digest" --arg runURL "${GITHUB_RUN_ID:+https://github.com/${GITHUB_REPOSITORY}/actions/runs/${GITHUB_RUN_ID}}" \
  '{version:1,$repository,$headSHA,$imageDigest,$runURL,checks:{"admitted-credentials":"passed","pod-wide-mount-regression":"passed","container-credentials":"passed","dispatcher-recovery":"skipped"}}' > "$out"
