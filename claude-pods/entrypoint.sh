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
# a stale persisted .tmux.conf with continuum auto-restore once kept
# resurrecting dead rc/work sessions and broke RC auto-start. Re-sync these on
# every boot. (User-editable state like nvim plugins, shell history, repos is
# NOT touched; user shell customization belongs in $ZSH_CUSTOM, also untouched.)
cp -f /opt/home-skel/.tmux.conf "$HOME/.tmux.conf" 2>/dev/null || true
cp -f /opt/home-skel/.zshrc     "$HOME/.zshrc"     2>/dev/null || true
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
# Remote Control starts unattended, so set per-directory trust before tmux.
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

# Install tmux plugins (resurrect/continuum) via tpm if missing.
# tpm install needs a running tmux server with the conf sourced.
if [ -d "$HOME/.tmux/plugins/tpm" ] && [ ! -d "$HOME/.tmux/plugins/tmux-resurrect" ]; then
  tmux new-session -d -s _tpm 2>/dev/null
  tmux source-file "$HOME/.tmux.conf" 2>/dev/null
  "$HOME/.tmux/plugins/tpm/bin/install_plugins" >/dev/null 2>&1 || true
  tmux kill-session -t _tpm 2>/dev/null
fi

# Clear orphaned nvim swap files. Panes/sessions killed (not :q'd) leave swap
# files behind, so opening a file later triggers nvim's E325 "swap already
# exists" recovery prompt — the annoying split-looking dialog. At boot no nvim
# is running yet, so every swap file in this dir is by definition an orphan.
rm -f "$HOME"/.local/state/nvim/swap/*.sw[a-p] 2>/dev/null || true

# Load the mounted subscription before starting Remote Control.
# Same helper and same path the desloppify runner uses, so the two pods
# authenticate the same way. preflight_credential prefers the work token,
# falls back to personal, and only then to the CLI's own login file --
# and it clears ANTHROPIC_API_KEY, which would otherwise silently outrank
# the token and bill per-token against the API account instead of the
# subscription.
# shellcheck source=lib/claude-account.sh
. "${CLAUDE_ACCOUNT_LIB:-/usr/local/share/claude-pods/lib/claude-account.sh}" 2>/dev/null \
  && preflight_credential \
  || echo "WARNING: no credential helper; RC will use whatever login it finds" >&2

# Always-on Remote Control, the way that actually survives: run interactive
# `claude --remote-control` in a dedicated `rc` tmux session that we NEVER
# attach to. Why this works where the others didn't:
#   - server mode (`claude remote-control`) came up Capacity 0/32 headless
#     -> phone spun. Avoided.
#   - interactive RC inside an *attached* pane died on SIGHUP when you closed
#     the terminal -> phone lost it. Avoided: nothing ever attaches to `rc`,
#     so there's no terminal to close and no HUP; tmux holds the pty, claude
#     stays up + connectable.
tmux kill-server 2>/dev/null
tmux start-server 2>/dev/null
# Include the workspace name so two copies of the same repo are distinct.
RC_DIR="$(cat /workspace/.primary-repo 2>/dev/null || echo /workspace)"
[ -d "$RC_DIR" ] || RC_DIR=/workspace
RC_NAME="$HOSTNAME $(basename "$RC_DIR") $(date '+%m-%d %H:%M')"
# -e passes the token into the new session explicitly. Exporting it in
# this shell is not enough: `tmux kill-server` above discards the server
# environment, and a new-session's command does not inherit this
# process's exports -- verified in the pod, where a var exported here
# arrived empty inside the session. tmux 3.2+ supports -e; the image
# ships 3.5a.
tmux new-session -d -s rc -c "$RC_DIR" -e "RC_NAME=$RC_NAME" \
  ${CLAUDE_CODE_OAUTH_TOKEN:+-e "CLAUDE_CODE_OAUTH_TOKEN=$CLAUDE_CODE_OAUTH_TOKEN"} \
  ${CLAUDE_ACCOUNT:+-e "CLAUDE_ACCOUNT=$CLAUDE_ACCOUNT"} \
  'while true; do claude --remote-control "$RC_NAME"; echo "RC exited. Restarting in 5s"; sleep 5; done'

# The `work` layout (nvim + claude + shell) is built by `rclaude N` on attach
# (needs a real TTY). It's separate from the `rc` session above. Run
# `rclaude N` from any machine to start/attach work.
exec sleep infinity
