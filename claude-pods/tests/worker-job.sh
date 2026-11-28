#!/usr/bin/env bash
# worker/run-job.sh creates a Job nobody watches start, so what it gets
# wrong is found hours later on the card. This drives it against a fake
# kubectl and checks the Job it would create: the worker's exact argv,
# the digest-pinned image and the refusal of a bare tag, labels that keep
# it out of every selector written for the session and pool pods, no
# PVC, no seed key, no ordinal repo lists, and the retry and shutdown
# settings the dispatcher-owned attempt model depends on.
#
# Run: claude-pods/tests/worker-job.sh
set -uo pipefail
fail=0
here=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
script="$here/worker/run-job.sh"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

mkdir -p "$tmp/bin"
# The fake kubectl answers the one read the launcher makes with
# FAKE_IMAGE, records the Job it is asked to create, and rejects anything
# else: the launcher must not need more of the cluster than that.
cat > "$tmp/bin/kubectl" <<EOF
#!/bin/sh
echo "kubectl \$*" >> "$tmp/calls.log"
case "\$*" in
  "get statefulset claude-task -n claude-pods -o jsonpath={.spec.template.spec.containers[0].image}") printf '%s' "\$FAKE_IMAGE" ;;
  "create -f -") cat > "$tmp/job.yaml" ;;
  *) echo "unexpected kubectl \$*" >&2; exit 99 ;;
esac
EOF
chmod +x "$tmp/bin/kubectl"

run() {
  : > "$tmp/calls.log"
  rm -f "$tmp/job.yaml"
  PATH="$tmp/bin:$PATH" bash "$script" "$@" 2>&1
}
check() {
  local what=$1 want=$2 got=$3
  if [ "$want" != "$got" ]; then
    echo "FAIL: $what"
    echo "      want [$want] got [$got]"
    fail=1
  fi
}
job() { yq -r "$1" "$tmp/job.yaml"; }

pinned='ghcr.io/christopherscot/claude-task:latest@sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef'

# 1. The worker's argv, verbatim and in order, on the image's entrypoint.
out=$(FAKE_IMAGE=$pinned run author abc123task Owner/Repo.Name ABCDEFGHIJKLMNOPQRSTUV2345); rc=$?
check "launches a well-formed command" 0 "$rc"
[ -f "$tmp/job.yaml" ] || { echo "FAIL: no Job was created"; echo "$out"; fail=1; }
check "worker argv" "author abc123task Owner/Repo.Name ABCDEFGHIJKLMNOPQRSTUV2345" \
  "$(job '.spec.template.spec.containers[0].args | join(" ")')"
check "the entrypoint is the image's, not overridden" "null" "$(job '.spec.template.spec.containers[0].command')"

# 2. Each attempt records the digest it ran on, never a bare tag.
check "image is the pinned digest" "$pinned" "$(job '.spec.template.spec.containers[0].image')"
out=$(FAKE_IMAGE=ghcr.io/christopherscot/claude-task:latest run author abc123task Owner/Repo ABCDEFGHIJKLMNOPQRSTUV2345); rc=$?
check "refuses a mutable tag" 1 "$rc"
printf '%s' "$out" | grep -q 'not digest-pinned' || { echo "FAIL: a mutable tag is not explained"; fail=1; }
check "creates nothing on a mutable tag" 0 "$(grep -c '^kubectl create' "$tmp/calls.log")"

# 3. Identity: a name per command, labels that match no other selector.
FAKE_IMAGE=$pinned run test abc123task Owner/Repo ABCDEFGHIJKLMNOPQRSTUV2345 >/dev/null
check "name is the stage and lowercased command" "kaneo-test-abcdefghijklmnopqrstuv2345" "$(job '.metadata.name')"
check "namespace" "claude-pods" "$(job '.metadata.namespace')"
for path in .metadata.labels .spec.template.metadata.labels; do
  check "$path app" "kaneo-worker" "$(job "$path.app")"
  check "$path stage" "test" "$(job "$path[\"kaneo/stage\"]")"
  check "$path task" "abc123task" "$(job "$path[\"kaneo/task\"]")"
  check "$path command" "ABCDEFGHIJKLMNOPQRSTUV2345" "$(job "$path[\"kaneo/command\"]")"
done
check "repository is recorded" "Owner/Repo" "$(job '.metadata.annotations["kaneo/repo"]')"
check "matches no session-sleep or pool selector" 0 \
  "$(grep -cE 'app: *(claude-session|claude-task)\b' "$tmp/job.yaml")"
FAKE_IMAGE=$pinned run merge abc123task Owner/Repo ZZZZZZZZZZZZZZZZZZZZZZZZZZ >/dev/null
check "a second command gets its own name" "kaneo-merge-zzzzzzzzzzzzzzzzzzzzzzzzzz" "$(job '.metadata.name')"

# 4. Nothing durable, nothing shared, nothing the seed Job holds.
check "no PersistentVolumeClaim" 0 "$(grep -c 'persistentVolumeClaim:' "$tmp/job.yaml")"
check "every volume is an emptyDir or a secret" "" \
  "$(job '.spec.template.spec.volumes[] | select(.emptyDir == null and .secret == null) | .name')"
check "the read-only reference key feeds the init container" "garage-s3-reference" \
  "$(job '.spec.template.spec.initContainers[0].envFrom[0].secretRef.name')"
check "the seed key is never mounted" 0 "$(grep -c garage-s3-seed "$tmp/job.yaml")"
check "init container writes as the worker's uid" "1000" "$(job '.spec.template.spec.initContainers[0].securityContext.runAsUser')"
check "no per-ordinal repo lists" 0 "$(grep -c claude-repos "$tmp/job.yaml")"
check "init container fails the pod on an empty pull" "exit 1" \
  "$(job '.spec.template.spec.initContainers[0].args[0]' | grep -oE 'exit 1' | head -1)"

# 5. One attempt per Job; retries and recovery belong to the dispatcher.
check "backoffLimit" "0" "$(job '.spec.backoffLimit')"
check "restartPolicy" "Never" "$(job '.spec.template.spec.restartPolicy')"
check "completions" "1" "$(job '.spec.completions')"
# The worker's shutdown budgets: author 120s checkpoint + 30s report,
# test 90s report + 30s reset, plus tool kill delays.
grace=$(job '.spec.template.spec.terminationGracePeriodSeconds')
[ "$grace" -ge 180 ] 2>/dev/null || { echo "FAIL: terminationGracePeriodSeconds is $grace, below the worker's 180s shutdown budget"; fail=1; }
check "no preStop hook: SIGTERM reaches PID 1 directly" "null" "$(job '.spec.template.spec.containers[0].lifecycle')"

# 6. Bad input is refused before the cluster is asked anything.
for args in "author abc123task Owner/Repo" "deploy abc123task Owner/Repo ABC" "author abc123task Owner/Repo 'A;B'" \
            "author abc123task not-a-slug ABC" "author abc123task Owner/Repo -ABC" "author 'a b' Owner/Repo ABC"; do
  eval "set -- $args"
  out=$(run "$@"); rc=$?
  check "refuses [$args]" 2 "$rc"
  check "asks the cluster nothing for [$args]" 0 "$(grep -c '^kubectl' "$tmp/calls.log")"
done

[ "$fail" -eq 0 ] && echo "PASS: run-job.sh creates one digest-pinned, PVC-free, distinctly labelled Job carrying the worker's exact argv"
exit "$fail"
