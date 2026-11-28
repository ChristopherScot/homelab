#!/usr/bin/env bash
# Run one dispatcher-issued command as a Job from job.yaml.
#
#   claude-pods/worker/run-job.sh <author|test|merge> <task> <owner/repo> <command>
#
# The four arguments are the worker's own argv, passed through unchanged.
# The command ID must be one the dispatcher issued for this task: the
# worker fetches the frozen prompt by it, and the dispatcher refuses an
# ID it does not know, so a made-up one produces a failed Job and no
# work. Nothing here talks to the board.
#
# The image is read from the claude-task StatefulSet, where the updater
# pins it by digest. A bare tag is refused rather than launched: an
# attempt has to record the exact image it ran.
set -euo pipefail
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ns=claude-pods

usage() {
  echo "usage: $0 <author|test|merge> <task> <owner/repo> <command>" >&2
  exit 2
}
[ "$#" -eq 4 ] || usage
stage=$1 task=$2 repo=$3 command=$4
case "$stage" in author|test|merge) ;; *) usage ;; esac
# The task and command become label values and the command part of the
# Job name, so they are held to what both accept; the worker checks the
# rest. Dispatcher command IDs are 26 base32 characters.
[[ "$task" =~ ^[A-Za-z0-9]([A-Za-z0-9_.-]{0,61}[A-Za-z0-9])?$ ]] || usage
[[ "$command" =~ ^[A-Za-z0-9]([A-Za-z0-9-]{0,48}[A-Za-z0-9])?$ ]] || usage
[[ "$repo" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]] || usage

image=$(kubectl get statefulset claude-task -n "$ns" -o jsonpath='{.spec.template.spec.containers[0].image}')
case "$image" in
  *@sha256:*) ;;
  *) echo "claude-task image is '$image', not digest-pinned; refusing to launch an attempt on a mutable tag" >&2; exit 1 ;;
esac

name="kaneo-$stage-$(tr '[:upper:]' '[:lower:]' <<<"$command")"
export NAME="$name" STAGE="$stage" TASK="$task" REPO="$repo" COMMAND="$command" IMAGE="$image"
yq '
  .metadata.name = strenv(NAME) |
  .metadata.labels["kaneo/stage"] = strenv(STAGE) |
  .metadata.labels["kaneo/task"] = strenv(TASK) |
  .metadata.labels["kaneo/command"] = strenv(COMMAND) |
  .metadata.annotations["kaneo/repo"] = strenv(REPO) |
  .spec.template.metadata.labels["kaneo/stage"] = strenv(STAGE) |
  .spec.template.metadata.labels["kaneo/task"] = strenv(TASK) |
  .spec.template.metadata.labels["kaneo/command"] = strenv(COMMAND) |
  .spec.template.spec.containers[0].image = strenv(IMAGE) |
  .spec.template.spec.containers[0].args = [strenv(STAGE), strenv(TASK), strenv(REPO), strenv(COMMAND)]
' "$here/job.yaml" | kubectl create -f -
echo "job/$name in $ns runs $stage for $task ($repo, command $command) on $image"
