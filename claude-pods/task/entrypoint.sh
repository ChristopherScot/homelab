#!/usr/bin/env bash
# One Job carries one frozen command. Fail before starting the worker if
# its skills or trust settings are unavailable.
set -euo pipefail

if [ "$#" -ne 4 ]; then
  echo "usage: entrypoint <author|test|merge> <task> <owner/repo> <command>" >&2
  exit 2
fi

workspace="${TASK_WORKSPACE:-/workspace}"
skills_src="${TASK_SKILLS_DIR:?set by task/Dockerfile}"
mkdir -p "$HOME/.claude/skills"
cp -Rf "$skills_src/." "$HOME/.claude/skills/"

# The worker clones the commanded repository after authorization. The CLI
# needs trust for its working directory before the first headless prompt.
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
' "$workspace" "$workspace/${3##*/}"

# Keep the worker as PID 1 so SIGTERM reaches its checkpoint handler.
exec kaneo-worker "$@"
