#!/usr/bin/env bash
# Build the Rex work layout for hands-on editing + chatting with Claude.
# Invoked in the pod by the `rclaude N [name] [dir]` wrapper on the Mac,
# which then holds the tunnel open for Rex for Mac to attach through.
#
# Usage (inside the pod):
#   rclaude-layout                 -> session "work" (the default)
#   rclaude-layout <name>          -> session "work-<name>" (parallel workspace)
#   rclaude-layout <name> <dir>    -> ... starting in <dir>
#
# Each session is independent (own nvim + claude + shell), so you can run
# several for different tasks and switch between them in the app. Idempotent:
# an existing session, including one Rex restored from the previous pod, is
# left exactly as it is.
#
# Layout per session "work[-name]" (window "code"):
#   left: neovim (editor) | right-top: claude | right-bottom: shell (term)
set -euo pipefail

NAME="${1:-}"
START_DIR="${2:-}"
if [ -n "$NAME" ]; then
  SESSION="work-${NAME}"
else
  SESSION="work"
fi

# Start dir: explicit 2nd arg (a path under /workspace like "infra", or an
# absolute path) — sets where nvim/claude open, so claude loads that repo's
# .mcp.json / CLAUDE.md. A bare name is resolved under /workspace. If omitted,
# uses the pod's primary repo (/workspace/.primary-repo), else /workspace.
if [ -n "$START_DIR" ]; then
  case "$START_DIR" in
    /*) ;;                              # absolute, leave as-is
    *)  START_DIR="/workspace/$START_DIR" ;;  # relative -> under /workspace
  esac
elif [ -f /workspace/.primary-repo ]; then
  START_DIR=$(cat /workspace/.primary-repo)
fi
[ -n "$START_DIR" ] && [ -d "$START_DIR" ] || START_DIR=/workspace

# Exit 3 is "no such session"; anything else (4: no server) is an error to
# show, not a reason to build.
status=0
rex session inspect "$SESSION" >/dev/null 2>&1 || status=$?
case "$status" in
  0) echo "Rex session $SESSION already exists; leaving it as it is"; exit 0 ;;
  3) ;;
  *) echo "rex: cannot inspect session $SESSION (exit $status); is the server up?" >&2; exit "$status" ;;
esac

# The claude block runs `claude --remote-control` so THIS session is also
# reachable from claude.ai/code + phone while you work in it. The pod's `rc`
# session (entrypoint) stays the durable, never-attached one. RC name (in the
# claude.ai/code list): the explicit name if given, else the start dir's
# basename (e.g. "app", "infra") so it's identifiable.
if [ -n "$NAME" ]; then rc_name="$NAME"; else rc_name="$(basename "$START_DIR")"; fi
# --shell=none runs the command as given; the login-shell form would not
# parse the `;`. Each program then execs zsh so the pane stays usable.
# `bash -c` takes $0 then $1, so the RC name rides in as $1 and needs no
# quoting; "claude-rc" is only what bash prints as the script name.
rex new "$SESSION" --window code --cwd "$START_DIR" --shell=none -- bash -c 'nvim .; exec zsh' >/dev/null
# From here a failed step would leave a one-pane session that the next run
# would take for a finished layout. Own what was started: tear it down.
trap 'rex kill "$SESSION" >/dev/null 2>&1' ERR
# `rex new` labels its first block "shell". Rename it to "editor" so the
# labels say what runs in them; INTERACTIVE.md and `rex focus` below use
# these names. Every block target is explicit: run from inside a Rex
# terminal, an omitted target would mean the caller's own block.
rex block rename -s "$SESSION" shell editor
rex split -s "$SESSION" -b editor --ratio 40 --label claude --cwd "$START_DIR" --shell=none -- \
  bash -c 'claude --remote-control "$1"; exec zsh' claude-rc "$rc_name" >/dev/null
rex split -s "$SESSION" -b claude --split below --ratio 40 --label term --cwd "$START_DIR" >/dev/null
# The layout is complete; a failed focus is cosmetic, so neither kill the
# session nor fail the run (the Mac wrapper opens the tunnel only on success).
trap - ERR
rex focus -s "$SESSION" editor || echo "warning: could not focus the editor block" >&2
echo "Rex session $SESSION is ready in $START_DIR"
