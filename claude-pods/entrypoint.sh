#!/usr/bin/env bash
# Start an interactive session on an existing home and workspace pair.
# The template in interactive.yaml mounts the credentials and volumes.
set +e

# $HOME (/home/node) is mounted on the persistent PVC, so the image's baked
# dotfiles (oh-my-zsh, nvim config, .zshrc) are shadowed on first boot. Seed
# them from the image's pristine copy (/opt/home-skel) if this is a fresh/empty
# home, so they persist AND stay user-editable. Marker file = already seeded.
if [ ! -f "$HOME/.home-seeded" ]; then
  cp -an /opt/home-skel/. "$HOME/" 2>/dev/null
  touch "$HOME/.home-seeded"
fi
# Image-managed config files always track the image (not frozen at first-seed):
# a stale persisted copy once kept old behaviour alive across image updates.
# Re-sync on every boot. (User-editable state like nvim plugins, shell
# history, repos is NOT touched; user shell customization belongs in
# $ZSH_CUSTOM, also untouched.)
cp -f /opt/home-skel/.zshrc "$HOME/.zshrc" 2>/dev/null || true
# Claude Code's own settings, re-synced for the same reason and then some: it
# carries DISABLE_UPDATES, and a PVC holding a copy without it would let the
# pod self-update again. Merged rather than overwritten - this file is also
# where a session's own `/config` changes land, and clobbering those on every
# boot would silently undo them.
if [ -f /opt/home-skel/.claude/settings.json ]; then
  mkdir -p "$HOME/.claude"
  if [ -f "$HOME/.claude/settings.json" ] && command -v jq >/dev/null 2>&1; then
    # Image wins on keys it sets; everything else the user has is kept.
    jq -s '.[0] * .[1]' "$HOME/.claude/settings.json" \
      /opt/home-skel/.claude/settings.json > "$HOME/.claude/settings.json.new" \
      2>/dev/null \
      && mv "$HOME/.claude/settings.json.new" "$HOME/.claude/settings.json" \
      || cp -f /opt/home-skel/.claude/settings.json "$HOME/.claude/settings.json"
  else
    cp -f /opt/home-skel/.claude/settings.json "$HOME/.claude/settings.json"
  fi
fi
git config --global credential.helper store
cp /run/secrets/git/.git-credentials "$HOME/.git-credentials" 2>/dev/null || true
chmod 600 "$HOME/.git-credentials" 2>/dev/null || true

# Authenticate gh for interactive shells and Claude subprocesses alike.
if [ -r /run/secrets/git/token ]; then
  GH_TOKEN="$(cat /run/secrets/git/token)" gh auth login --with-token \
    < /run/secrets/git/token >/dev/null 2>&1 \
    && gh auth setup-git >/dev/null 2>&1 \
    && echo "gh: authenticated as $(gh api user --jq .login 2>/dev/null)"
fi

# GCP auth: if the deploy key is mounted, activate it so gcloud is ready for
# ephemeral deploys on boot. Raw JSON (no base64).
if [ -f /run/secrets/gcp/key.json ]; then
  gcloud auth activate-service-account --key-file=/run/secrets/gcp/key.json --quiet 2>/dev/null \
    && gcloud config set project "$(cat /run/secrets/gcp/project 2>/dev/null)" --quiet 2>/dev/null \
    && gcloud auth configure-docker us-central1-docker.pkg.dev --quiet 2>/dev/null \
    && echo "gcloud authed for deploy" || echo "WARN: gcloud auth failed"
fi

# Keep the operator's existing checkouts and .primary-repo selection.
# Remote Control starts unattended, so set per-directory trust before Rex.
node -e '
const fs = require("fs"), os = require("os"), path = require("path");
const f = path.join(os.homedir(), ".claude.json");
let d = {};
try { d = JSON.parse(fs.readFileSync(f, "utf8")); } catch (e) {}
d.projects = d.projects || {};
// Strip the trailing slash the shell glob adds: Claude Code keys these by
// exact path ("/workspace/homelab"), so "/workspace/homelab/" writes an
// entry it never reads and the trust prompt comes back anyway.
const dirs = ["/workspace", ...process.argv.slice(1).map(s => s.replace(/\/+$/, ""))];
for (const dir of dirs) {
  const p = (d.projects[dir] = d.projects[dir] || {});
  p.hasTrustDialogAccepted = true;
  p.hasCompletedProjectOnboarding = true;
}
fs.writeFileSync(f, JSON.stringify(d, null, 2));
' /workspace/*/ 2>/dev/null || true

# Clear orphaned nvim swap files. Panes/sessions killed (not :q'd) leave swap
# files behind, so opening a file later triggers nvim's E325 "swap already
# exists" recovery prompt — the annoying split-looking dialog. At boot no nvim
# is running yet, so every swap file in this dir is by definition an orphan.
rm -f "$HOME"/.local/state/nvim/swap/*.sw[a-p] 2>/dev/null || true

# Load the mounted subscription before starting the Rex server: every
# terminal Rex opens inherits the server's environment, so exporting the
# token here is what puts it in front of claude. Same helper and same path
# the desloppify runner uses, so the two pods authenticate the same way.
# preflight_credential prefers the work token, falls back to personal, and
# only then to the CLI's own login file -- and it clears ANTHROPIC_API_KEY,
# which would otherwise silently outrank the token and bill per-token
# against the API account instead of the subscription.
# shellcheck source=lib/claude-account.sh
. "${CLAUDE_ACCOUNT_LIB:-/usr/local/share/claude-pods/lib/claude-account.sh}" 2>/dev/null \
  && preflight_credential \
  || echo "WARNING: no credential helper; RC will use whatever login it finds" >&2

# Rex's skill and SessionStart hook for Claude Code. The hook is what lets a
# restarted server resume Claude Code in the same conversation (Session
# Restore). Idempotent, and it edits settings.json in place rather than
# replacing it, so it and the merge above never undo each other.
rex skill setup --agent claude >/dev/null 2>&1 \
  || echo "WARNING: rex skill setup failed; Claude Code will not resume after a restart" >&2

# Always-on Remote Control: interactive `claude --remote-control` runs in a
# Rex session labelled `rc` that nothing ever attaches to. Rex holds the
# pty, so there is no terminal to close and no SIGHUP; claude stays up and
# connectable from claude.ai/code + phone. (Server mode, `claude
# remote-control`, came up Capacity 0/32 headless and the phone spun.)
#
# The server is this container's main process: its log is the pod log, and
# the SIGTERM of a pod stop lets it save its sessions.
#
# Rex restores the saved sessions from the home PVC on every boot, so a
# work layout survives a pod replacement. Whatever the restore brings back
# under the rc label (a shell, or a resumed claude without the loop around
# it), the helper below replaces it once the server answers; until then the
# readiness probe can briefly see the restored one. A pod whose rc cannot
# start is crippled, not degraded: stop the server so the container
# restarts and says so, instead of staying Ready without Remote Control.
# The helper's own commands never start a second server (REX_AUTOSTART=0,
# Dockerfile).
mkdir -p "$REX_RUNTIME_DIR"
# Include the workspace name so two copies of the same repo are distinct.
RC_DIR="$(cat /workspace/.primary-repo 2>/dev/null || echo /workspace)"
[ -d "$RC_DIR" ] || RC_DIR=/workspace
RC_NAME="$HOSTNAME $(basename "$RC_DIR") $(date '+%m-%d %H:%M')"
(
  until rex server status >/dev/null 2>&1; do sleep 1; done
  rex kill rc >/dev/null 2>&1
  # `bash -c` takes $0 then $1, so the name rides in as $1 and needs no
  # quoting; "rc-loop" is only what bash prints as the script name.
  rex new rc --cwd "$RC_DIR" --shell=none -- \
    bash -c 'while true; do claude --remote-control "$1"; echo "RC exited. Restarting in 5s"; sleep 5; done' rc-loop "$RC_NAME" \
    || { echo "FATAL: could not start the rc session; stopping the server so the pod restarts" >&2; rex server stop; }
) &

# The `work` layout (nvim + claude + shell) is built by `rclaude N` in its
# own Rex session, separate from `rc`.
#
# Listeners: the Unix socket for the CLI here, and loopback HTTP for Rex for
# Mac/iOS, which reach it through the tunnel `rclaude N` opens (ssh +
# kubectl port-forward). The port must equal the `rex` containerPort in
# interactive.yaml, which is what the tunnel forwards to by name.
# Loopback only: --allow-anonymous grants every connection a shell as this
# user, so the port must stay behind cluster access. The default log level
# narrates every CLI request; warn keeps the pod log to what needs attention.
exec rex server run --extra-listen http://127.0.0.1:7297 --allow-anonymous --log-level warn
