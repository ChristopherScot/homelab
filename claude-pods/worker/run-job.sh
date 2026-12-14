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
# Read the same digest as the dispatcher from the cache Deployment.
set -euo pipefail
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ns=claude-pods
render=false
if [[ ${1:-} == --render ]]; then
  [[ $# -eq 6 ]] || { echo "usage: $0 --render <digest-pinned image> <stage> <task> <owner/repo> <command>" >&2; exit 2; }
  render=true
  image=$2
  shift 2
fi

usage() {
  echo "usage: $0 <author|test|merge> <task> <owner/repo> <command>" >&2
  exit 2
}
[ "$#" -eq 4 ] || usage
stage=$1 task=$2 repo=$3 command=$4
case "$stage" in author|test|merge) ;; *) usage ;; esac
# The task and command become label values, and the command the tail of
# the Job name, so they are held to what Kubernetes accepts: label
# characters, and for the command DNS-label characters within a name of
# at most 63 ("kaneo-author-" plus 50). Dispatcher command IDs are 26
# base32 characters. The worker checks everything else, except one slip
# that would pass it: the worker clones https://github.com/<repo>.git, so
# a slug already ending in .git names a URL GitHub has no repository at
# and the attempt fails at the clone, blocking the card, instead of here.
[[ "$task" =~ ^[A-Za-z0-9]([A-Za-z0-9_.-]{0,61}[A-Za-z0-9])?$ ]] || usage
[[ "$command" =~ ^[A-Za-z0-9]([A-Za-z0-9-]{0,48}[A-Za-z0-9])?$ ]] || usage
[[ "$repo" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ && ! "$repo" =~ \.[Gg][Ii][Tt]$ ]] || usage

if ! "$render"; then
  image=$(kubectl get deployment claude-task-image-cache -n "$ns" -o json |
    yq -p=json -er '.spec.template.spec.containers | select(length == 1 and .[0].name == "cache") | .[0].image')
fi
if [[ ! "$image" =~ ^[^@[:space:]]+@sha256:[a-f0-9]{64}$ ]]; then
  echo "claude-task image '$image' is not digest-pinned" >&2
  exit 1
fi

name="kaneo-$stage-$(tr '[:upper:]' '[:lower:]' <<<"$command")"
render_job() {
  NAME="$name" STAGE="$stage" TASK="$task" REPO="$repo" COMMAND="$command" IMAGE="$image" yq '
  .metadata.name = strenv(NAME) |
  .metadata.annotations["kaneo/repo"] = strenv(REPO) |
  (.metadata.labels, .spec.template.metadata.labels) |= . + {
    "kaneo/stage": strenv(STAGE), "kaneo/task": strenv(TASK), "kaneo/command": strenv(COMMAND)
  } |
  .spec.template.spec.containers[0].image = strenv(IMAGE) |
  .spec.template.spec.containers[0].args = [strenv(STAGE), strenv(TASK), strenv(REPO), strenv(COMMAND)]
' "$here/job.yaml"
}
if "$render"; then
  render_job
  exit
fi
render_job | kubectl create -f -
echo "job/$name in $ns runs $stage for $task ($repo, command $command) on $image"
