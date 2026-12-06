#!/usr/bin/env bash
# worker/run-job.sh creates a Job nobody watches start, so what it gets
# wrong is found hours later on the card. This drives it against a fake
# kubectl and checks the Job it would create: the worker's exact argv,
# the digest-pinned image and the refusal of a bare tag, labels that keep
# it out of every selector written for the session and pool pods, no
# PVC, no seed key, no ordinal repo lists, and the retry and shutdown
# settings the dispatcher-owned attempt model depends on; and that the
# log collector maps the Job's labels, reads a new file from its start,
# and has redaction stages shaped so they replace.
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
  # backend is the template's own, not run-job.sh's (job.yaml says why).
  check "$path backend" "job" "$(job "$path[\"kaneo/backend\"]")"
done
check "repository is recorded" "Owner/Repo" "$(job '.metadata.annotations["kaneo/repo"]')"
check "matches no session-sleep or pool selector" 0 \
  "$(grep -cE 'app: *(claude-session|claude-task)\b' "$tmp/job.yaml")"
FAKE_IMAGE=$pinned run merge abc123task Owner/Repo ZZZZZZZZZZZZZZZZZZZZZZZZZZ >/dev/null
check "a second command gets its own name" "kaneo-merge-zzzzzzzzzzzzzzzzzzzzzzzzzz" "$(job '.metadata.name')"

# 4. Nothing durable, nothing shared, nothing the seed Job holds.
check "no PersistentVolumeClaim" 0 "$(grep -c 'persistentVolumeClaim:' "$tmp/job.yaml")"
check "only the API credential volume is projected" "kube-api-access" \
  "$(job '.spec.template.spec.volumes[] | select(.emptyDir == null and .secret == null) | .name')"
check "pod-wide credential mounting is disabled" "false" "$(job '.spec.template.spec.automountServiceAccountToken')"
check "only the worker mounts the projected token" "worker" \
  "$(job '.spec.template.spec | (.initContainers + .containers)[] | select(.volumeMounts[] | .name == "kube-api-access") | .name')"
check "the read-only reference key feeds the init container" "garage-s3-reference" \
  "$(job '.spec.template.spec.initContainers[0].envFrom[0].secretRef.name')"
check "the seed key is never mounted" 0 "$(grep -c garage-s3-seed "$tmp/job.yaml")"
check "init container writes as the worker's uid" "1000" "$(job '.spec.template.spec.initContainers[0].securityContext.runAsUser')"
check "no per-ordinal repo lists" 0 "$(grep -c claude-repos "$tmp/job.yaml")"

# 5. The reference pull is the gate: run the init container's script
#    against a fake aws and check it fails the pod unless every directory
#    a worker needs arrived, and that it pulls the right bucket to the
#    directory the worker's home is mounted at.
job '.spec.template.spec.initContainers[0].args[0]' > "$tmp/fetch.sh"
check "the pull lands in the worker's home" "/home/node/.claude" \
  "$(job '.spec.template.spec.initContainers[0].env[] | select(.name == "REFERENCE_DIR") | .value')"
check "the home volume is mounted where the pull lands" "/home/node" \
  "$(job '.spec.template.spec.initContainers[0].volumeMounts[] | select(.name == "home") | .mountPath')"
# The fake aws records its argv and creates the directories FAKE_AWS_DIRS
# names under the sync destination, like a bucket that holds only those;
# with FAKE_AWS_DENY set it fails instead, like a key the bucket refuses.
cat > "$tmp/bin/aws" <<EOF
#!/bin/sh
echo "aws \$*" >> "$tmp/calls.log"
# aws s3 sync <source> <destination> ...
dest=\$4
[ -z "\$FAKE_AWS_DENY" ] || { echo "AccessDenied" >&2; exit 1; }
for d in \$FAKE_AWS_DIRS; do mkdir -p "\$dest/\$d"; done
EOF
chmod +x "$tmp/bin/aws"
fetch() {
  : > "$tmp/calls.log"
  rm -rf "$tmp/ref"; mkdir -p "$tmp/ref"
  FAKE_AWS_DIRS=$1 REFERENCE_DIR="$tmp/ref" PATH="$tmp/bin:$PATH" sh "$tmp/fetch.sh" 2>&1
}
# The list a worker needs is written in the seed Job and copied into the
# init gate; read it from the seed Job, and refuse to go on without it,
# so the loops below cannot pass against an empty list if either script
# is rewritten in a shape the pattern does not see.
loop='for d in [a-z ]+; do'
seed_list=$(grep -m1 -oE "$loop" "$here/worker/seed-reference-job.yaml")
[ -n "$seed_list" ] || { echo "FAIL: cannot read the directory list from seed-reference-job.yaml"; exit 1; }
check "the init list matches what the seed Job uploads" "$seed_list" "$(grep -oE "$loop" "$tmp/fetch.sh")"
needed=${seed_list#for d in }; needed=${needed%; do}
out=$(fetch "$needed"); rc=$?
check "a complete pull succeeds" 0 "$rc"
check "syncs the reference bucket into the home" 1 \
  "$(grep -c "^aws s3 sync s3://claude-reference/ $tmp/ref/ " "$tmp/calls.log")"
for missing in $needed; do
  dirs=$(printf '%s\n' $needed | grep -vx "$missing" | tr '\n' ' ')
  out=$(fetch "$dirs"); rc=$?
  check "a pull without $missing fails the pod" 1 "$rc"
  printf '%s' "$out" | grep -q "reference pull left no $missing" || { echo "FAIL: missing $missing is not named"; fail=1; }
  printf '%s' "$out" | grep -q "seed-reference-job.yaml" || { echo "FAIL: missing $missing does not point at the seed Job"; fail=1; }
done
# A denied key fails the sync, and the pod with it, before any directory
# check could blame the bucket's contents.
out=$(FAKE_AWS_DENY=1 fetch "$needed"); rc=$?
check "a denied sync fails the pod" 1 "$rc"
printf '%s' "$out" | grep -q AccessDenied || { echo "FAIL: a denied sync does not show aws's error"; fail=1; }
check "a denied sync is not blamed on the bucket" 0 \
  "$(printf '%s' "$out" | grep -c "reference pull left no")"

# 6. One attempt per Job; retries and recovery belong to the dispatcher.
check "backoffLimit" "0" "$(job '.spec.backoffLimit')"
check "restartPolicy" "Never" "$(job '.spec.template.spec.restartPolicy')"
check "completions" "1" "$(job '.spec.completions')"
# 180 is the worker's shutdown budget; job.yaml derives it.
grace=$(job '.spec.template.spec.terminationGracePeriodSeconds')
[ "$grace" -ge 180 ] 2>/dev/null || { echo "FAIL: terminationGracePeriodSeconds is $grace, below the worker's 180s shutdown budget"; fail=1; }
check "no preStop hook: SIGTERM reaches PID 1 directly" "null" "$(job '.spec.template.spec.containers[0].lifecycle')"
# Applied unfilled, the template must fail as usage, never boot the
# entrypoint's no-argument pool shape and idle.
check "the unfilled template carries one placeholder argument" 1 \
  "$(yq '.spec.template.spec.containers[0].args | length' "$here/worker/job.yaml")"

# 6b. The same worker as the pool StatefulSet runs, with what it needs
#     written in both manifests (their headers say so). Hold the parts
#     that are the worker's needs rather than the pod's shape equal, so
#     a secret or variable added to one cannot be missed in the other.
#     The per-ordinal repo lists are the pool's alone, and the backend
#     name is the Job's alone (job.yaml says why at its entry).
check "the Job names its backend for the worker's log lines" "job" \
  "$(job '.spec.template.spec.containers[0].env[] | select(.name == "KANEO_WORKER_BACKEND") | .value')"
check "the pool StatefulSet leaves the backend name to the dispatcher's launch.sh" "" \
  "$(yq '.spec.template.spec.containers[0].env[] | select(.name == "KANEO_WORKER_BACKEND") | .value' "$here/task/statefulset.yaml")"
for path in '[.spec.template.spec.containers[0].env[] | select(.name != "KANEO_WORKER_BACKEND")]' \
            '.spec.template.spec.containers[0].resources' \
            '.spec.template.spec.terminationGracePeriodSeconds' '.spec.template.spec.serviceAccountName' \
            '.spec.template.spec.imagePullSecrets' \
            '[.spec.template.spec.containers[0].volumeMounts[] | select(.mountPath | test("^/run/secrets/") and .name != "repos")]'; do
  check "worker container agrees with task/statefulset.yaml on $path" \
    "$(yq -o=json -I=0 "$path" "$here/task/statefulset.yaml")" "$(yq -o=json -I=0 "$path" "$here/worker/job.yaml")"
done

# 7. Bad input is refused before the cluster is asked anything. Owner/Repo.git
#    is a slug the worker would clone from a URL that does not exist
#    (run-job.sh says how).
for args in "author abc123task Owner/Repo" "deploy abc123task Owner/Repo ABC" "author abc123task Owner/Repo 'A;B'" \
            "author abc123task not-a-slug ABC" "author abc123task Owner/Repo -ABC" "author 'a b' Owner/Repo ABC" \
            "author abc123task Owner/Repo.git ABC" "author abc123task Owner/Repo.GIT ABC"; do
  eval "set -- $args"
  out=$(run "$@"); rc=$?
  check "refuses [$args]" 2 "$rc"
  check "asks the cluster nothing for [$args]" 0 "$(grep -c '^kubectl' "$tmp/calls.log")"
done

# 8. The log collector (app-of-apps/apps/monitoring.yaml) keys a retained
#    line on the Job's kaneo/* pod labels; a label renamed here without
#    its mapping is a run nobody can find once the pod is gone. It has
#    to read a new log file from its start (the comment at
#    onlyGatherNewLogLines says what the default lost), and the labels
#    it moves into structured metadata have to be ones this map makes
#    (the only source of keys here, since no stage extracts fields), or
#    the move is a silent no-op and every run mints its own stream.
podlogs=$(yq '.spec.sources[] | select(.chart == "k8s-monitoring") | .helm.valuesObject.podLogsViaLoki' "$here/../app-of-apps/apps/monitoring.yaml")
[ -n "$podlogs" ] && [ "$podlogs" != null ] || { echo "FAIL: cannot read podLogsViaLoki from app-of-apps/apps/monitoring.yaml"; exit 1; }
check "the collector reads a new log file from its start" "false" "$(yq '.onlyGatherNewLogLines' <<<"$podlogs")"
FAKE_IMAGE=$pinned run author abc123task Owner/Repo ABCDEFGHIJKLMNOPQRSTUV2345 >/dev/null
labels=$(job '.spec.template.metadata.labels | keys[] | select(test("^kaneo/"))')
[ -n "$labels" ] || { echo "FAIL: the pod template carries no kaneo/* labels to map"; fail=1; }
for label in $labels; do
  check "the collector maps pod label $label into Loki" 1 "$(yq "[.labels[] | select(. == \"$label\")] | length" <<<"$podlogs")"
done
for name in $(yq '.structuredMetadata[]' <<<"$podlogs"); do
  check "structured metadata $name is a label the collector makes" 1 "$(yq "[.labels | keys[] | select(. == \"$name\")] | length" <<<"$podlogs")"
done
#    The redaction stages: monitoring.yaml says at extraLogProcessingStages
#    why each expression is one capture group around the whole shape
#    (#271, #272). Alloy is not run here, so this holds that shape, not
#    the replacement: exactly one group, no other parenthesis inside it
#    (escaped or not; no shape here has one), nothing outside it, and
#    no "(?" prefix (the non-capturing kind replaces nothing, and no
#    shape here needs a named group). Only stage.replace blocks are
#    read; a stage of another kind needs its own reading.
stages=$(yq -r '.extraLogProcessingStages' <<<"$podlogs")
expressions=$(sed -n '/^ *stage\.replace {/,/^ *}/ s/^ *expression *= *"\(.*\)" *$/\1/p' <<<"$stages")
check "every stage.replace has an expression this test can read" "$(grep -c '^ *stage\.replace {' <<<"$stages")" "$(grep -c . <<<"$expressions")"
[ "$(grep -c '^ *stage\.replace {' <<<"$stages")" -gt 0 ] || { echo "FAIL: the collector has no stage.replace block to check"; fail=1; }
while read -r expression; do
  [ -n "$expression" ] || continue
  check "redaction expression $expression is one capture group around the whole shape" 1 "$(grep -cx '([^?()][^()]*)' <<<"$expression")"
done <<<"$expressions"

[ "$fail" -eq 0 ] && echo "PASS: run-job.sh creates one digest-pinned, PVC-free, distinctly labelled Job carrying the worker's exact argv, and the collector keeps and redacts its log"
exit "$fail"
