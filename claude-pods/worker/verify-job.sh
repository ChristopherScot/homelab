#!/usr/bin/env bash
# Verify the worker's Kubernetes identity in a disposable, single-node cluster.
set -euo pipefail
root=$(git rev-parse --show-toplevel)
sha=$(git -C "$root" rev-parse HEAD)
out=${1:-worker-job-evidence.json}
# Invalidate any previous result before attempting a new verification.
rm -f -- "$out"
checks='{"admitted-credentials":"skipped","pod-wide-mount-regression":"skipped","container-credentials":"skipped","dispatcher-recovery":"skipped"}'
mark() { checks=$(jq -c --arg check "$1" --arg result "$2" '.[$check]=$result' <<<"$checks"); }
tmp=$(mktemp -d)
name="worker-verify-$(basename "$tmp" | tr '[:upper:].' '[:lower:]-')"
image="docker.io/library/claude-task-verify:${sha}"
export KUBECONFIG="$tmp/kubeconfig"
cleanup() {
  if [[ ${digest:-} =~ ^sha256:[0-9a-f]{64}$ ]]; then
    jq -n --argjson checks "$checks" --arg repository "${GITHUB_REPOSITORY:-$(git remote get-url origin | sed -E 's#.*github.com[:/]##;s#\.git$##')}" \
      --arg headSHA "$sha" --arg imageDigest "$digest" --arg runURL "${GITHUB_RUN_ID:+https://github.com/${GITHUB_REPOSITORY}/actions/runs/${GITHUB_RUN_ID}}" \
      '{version:1,$repository,$headSHA,$imageDigest,$runURL,$checks}' > "$out"
  fi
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
  jq -e --arg ref "$ref" '
    .spec as $p |
    [$p.volumes[] | select(any(.projected.sources[]?; has("serviceAccountToken"))) | .name] as $tokens |
    ([$p.containers[] | select(.name=="worker") | .image] == [$ref]) and
    all($p.initContainers[].volumeMounts[]?; .name as $name | ($tokens|index($name)) == null) and
    any($p.containers[] | select(.name=="worker") | .volumeMounts[];
        .name as $name | ($tokens|index($name)) != null and .readOnly and .mountPath=="/var/run/secrets/kubernetes.io/serviceaccount")' >/dev/null
}
admit "$tmp/job.yaml" > "$tmp/pod.json"
mark admitted-credentials failed
credential_mounts < "$tmp/pod.json"
mark admitted-credentials passed
yq '.spec.template.spec.automountServiceAccountToken = true' "$tmp/job.yaml" > "$tmp/regression.yaml"
admit "$tmp/regression.yaml" > "$tmp/regression.json"
mark pod-wide-mount-regression failed
if credential_mounts < "$tmp/regression.json"; then
  echo "credential check accepted the previous pod-wide mount" >&2
  exit 1
fi
mark pod-wide-mount-regression passed
# Use the rendered mounts unchanged and probe them from the actual containers.
yq '.spec.template.spec.initContainers[0].command = ["sh","-ec","test ! -e /var/run/secrets/kubernetes.io/serviceaccount/token"] |
    .spec.template.spec.initContainers[0].args = [] |
    .spec.template.spec.containers[0].command = ["sh","-ec","cd /var/run/secrets/kubernetes.io/serviceaccount && test -s token && test -s ca.crt && test \"$(cat namespace)\" = claude-pods"] |
    .spec.template.spec.containers[0].args = []' "$tmp/job.yaml" | kubectl create -f -
if ! kubectl -n claude-pods wait --for=condition=complete job/kaneo-test-verify --timeout=240s; then
  # A terminated probe with a nonzero exit is a test failure. A container
  # that never ran (image pull, scheduling) has no credential verdict.
  if kubectl -n claude-pods get pods -l job-name=kaneo-test-verify -o json | jq -e     'any(.items[] | (.status.initContainerStatuses[]?, .status.containerStatuses[]?); (.state.terminated.exitCode // 0) != 0)' >/dev/null; then
    mark container-credentials failed
  fi
  kubectl -n claude-pods describe pods -l job-name=kaneo-test-verify >&2
  exit 1
fi
mark container-credentials failed
kubectl -n claude-pods get pods -l job-name=kaneo-test-verify -o json |
  jq -e --arg ref "$ref" '[.items[].spec.containers[] | select(.name=="worker") | .image] == [$ref]' >/dev/null
mark container-credentials passed
