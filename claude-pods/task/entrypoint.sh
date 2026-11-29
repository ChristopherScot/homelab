#!/usr/bin/env bash
# Boot for the task-worker image (task/Dockerfile), in one of two shapes:
#
#   entrypoint                                        pool pod (statefulset.yaml)
#   entrypoint <author|test|merge> <task> <owner/repo> <command>
#                                                     one command (../worker/job.yaml)
#
# Both make sure the agent's home has what the worker expects. The pool pod
# then clones its repo list and idles for the dispatcher to exec a stage
# into it. The one-command shape takes its role and repository from its
# arguments - never from the hostname, which under a Job is a random
# suffix - prepares trust for the one repository the worker will clone,
# and becomes the worker, so the container's PID 1 is what receives
# SIGTERM and the Job ends when the command does.
#
# A copy of the repo-clone and trust steps of ../entrypoint.sh, not a
# shared lib: lib/ and *.sh under claude-pods/ are session-image source,
# and touching them rolls that image. README.md schedules the merge. The
# interactive-only steps (shell/editor home, gh and gcloud login, tmux
# plugins, the Remote Control session) are left out; the Dockerfile's
# gitconfig comment says why no login step is needed here.
#
# TASK_WORKSPACE and TASK_SECRETS_DIR are seams for
# tests/task-entrypoint.sh; the pod sets neither. TASK_SKILLS_DIR is set
# by the image.
set -u

case "$#" in
  0) # A pool pod serves two dozen repos for as long as it lives; a boot
     # step that fails is reported and the pod still comes up.
     setup_failed() { echo "WARN: $1" >&2; }
     ;;
  4) # A Job has nobody to read a warning. A stage without its skills
     # would run to completion and report as if it had them; one with a
     # trust prompt waiting for an answer would stall for hours. Ending
     # the attempt here fails the Job in seconds, with the reason in its
     # log, and the dispatcher's unclaimed timer reissues the command.
     setup_failed() { echo "ERROR: $1" >&2; exit 1; }
     ;;
  *) echo "usage: entrypoint [<author|test|merge> <task> <owner/repo> <command>]" >&2; exit 2 ;;
esac

workspace="${TASK_WORKSPACE:-/workspace}"
secrets="${TASK_SECRETS_DIR:-/run/secrets}"
skills_src="${TASK_SKILLS_DIR:?set by task/Dockerfile}"

# Skills are image-managed: image files overwrite the home's copy every
# boot, whether that home is a PVC or the reference material a Job's init
# container pulled. A file only the home has is left alone. A source
# that is missing fails the copy like any other cause, with cp's own
# line above the report.
mkdir -p "$HOME/.claude/skills" \
  && cp -rf "$skills_src/." "$HOME/.claude/skills/" \
  || setup_failed "could not seed skills from $skills_src into $HOME/.claude/skills"

dirs=()
if [ "$#" -eq 4 ]; then
  # The worker clones the commanded repository itself, with the mounted
  # token, once the dispatcher has authorized the command; only its trust
  # entry is prepared here. The path must be where the worker clones to:
  # /workspace/<last path element of owner/repo>, suffix and all.
  dirs+=("$workspace/$(basename "$3")")
  run=(kaneo-worker "$@")
else
  run=(sleep infinity)
  # The clones below are the one git call the worker does not wrap, so they
  # need the token in their own environment; a private repo cloned without
  # it fails here and surfaces hours later as a stage with no checkout.
  if [ -r "$secrets/git/token" ]; then
    GH_TOKEN="$(cat "$secrets/git/token")"
    export GH_TOKEN
  else
    echo "WARN: no git token at $secrets/git/token; private repos will not clone" >&2
  fi
  # Optional startup clones warm the workspace; workers clone missing assignments after authorization.
  ORD="${HOSTNAME##*-}"
  REPOS="$(cat "$secrets/repos/pod${ORD}" 2>/dev/null || echo "${CLONE_REPOS:-}")"
  echo "pod ordinal=$ORD -> $(echo "$REPOS" | wc -w) repo(s)"
  for r in $(echo "${REPOS:-}" | tr ',\n' '  '); do
    [ -z "$r" ] && continue
    case "$r" in
      http*://*|git@*) url="$r" ;;
      */*)             url="https://github.com/$r.git" ;;
      *)               echo "skip unrecognized repo ref: $r"; continue ;;
    esac
    dir="$workspace/$(basename "$r" .git)"
    dirs+=("$dir")
    if [ -d "$dir/.git" ]; then
      echo "repo present: $dir"
    else
      echo "cloning $url -> $dir"
      git clone "$url" "$dir" || echo "WARN: clone failed: $url"
    fi
  done
fi

# Pre-trust the workspace and every repo in it. The worker runs `claude -p`
# with the repo as its working directory; the interactive image found the
# CLI waiting on "Is this a project you trust?" for a directory it had not
# been told about, and nothing is attached here to answer.
node -e '
const fs = require("fs"), os = require("os"), path = require("path");
const f = path.join(os.homedir(), ".claude.json");
let d = {};
try { d = JSON.parse(fs.readFileSync(f, "utf8")); } catch (e) {}
d.hasCompletedOnboarding = true;
d.projects = d.projects || {};
for (const dir of process.argv.slice(1)) {
  const p = (d.projects[dir] = d.projects[dir] || {});
  p.hasTrustDialogAccepted = true;
  p.hasCompletedProjectOnboarding = true;
}
fs.writeFileSync(f, JSON.stringify(d, null, 2));
' "$workspace" "${dirs[@]}" || setup_failed "could not write $HOME/.claude.json"

exec "${run[@]}"
