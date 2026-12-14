#!/usr/bin/env bash
# Run by claude-task-image.yml inside the freshly built image with
# --network=none, a read-only root and empty /home/node and /workspace:
# the worker must be able to start without a persistent home.
set -euo pipefail

fail() { echo "FAIL: $*" >&2; exit 1; }

test "$(id -u)" = 1000 || fail "not running as uid 1000"
test -w "$HOME" || fail "$HOME is not writable"

for tool in kaneo-worker claude git gh bash sh timeout; do
  command -v "$tool" >/dev/null || fail "missing worker tool: $tool"
done
# Build/test tools the image is meant to ship for the agent. This is the
# image's contract, not a transcription of the allow-list: that file also
# permits golangci-lint, python3 and pytest, which neither image installs.
for tool in go gofmt make gcc node npm npx tsc tsx jq yq rg curl \
            kubectl helm tofu agent-browser kbrowser; do
  command -v "$tool" >/dev/null || fail "missing build/test tool: $tool"
done

# Interactive-only tooling must be gone.
for tool in tmux nvim vim zsh gcloud gsutil starship zoxide eza fzf lazygit \
            delta direnv croc kaneo dlv gopls goimports gofumpt \
            rclaude-layout tmux-sessionizer dp; do
  ! command -v "$tool" >/dev/null || fail "interactive tool present: $tool"
done
test ! -e /opt/home-skel || fail "/opt/home-skel (interactive home skeleton) present"

# The worker binary runs and refuses the wrong argv before touching anything.
rc=0; kaneo-worker >/dev/null 2>&1 || rc=$?
test "$rc" = 2 || fail "kaneo-worker without arguments exited $rc, expected usage (2)"
# What the worker looks for by path.
settings=/usr/local/share/claude-pods/prompts/nightly-settings.json
jq -e '.permissions.allow | length > 0' "$settings" >/dev/null || fail "$settings has no allow-list"
bash /usr/local/share/claude-pods/lib/maintenance.sh warn || fail "maintenance.sh warn failed"
test -n "${TASK_SKILLS_DIR:-}" || fail "TASK_SKILLS_DIR is not set in the image environment"
test -f "$TASK_SKILLS_DIR/kernel/SKILL.md" || fail "kernel skill not baked under $TASK_SKILLS_DIR"

# git goes through gh, which reads the GH_TOKEN the worker injects.
git config --system --get-all credential.https://github.com.helper | grep -q 'gh auth git-credential' \
  || fail "system gitconfig does not route github.com credentials through gh"
test "${DISABLE_UPDATES:-}" = 1 || fail "DISABLE_UPDATES is not set in the image environment"

# The CLI starts offline.
claude --version >/dev/null || fail "claude --version failed"
go version >/dev/null
kubectl version --client >/dev/null
helm version >/dev/null
tofu version >/dev/null

# A missing command must never leave a waiting worker. A complete argv
# reaches the worker, which rejects an empty command ID before fetching.
rc=0; timeout 5 /usr/local/bin/entrypoint >/dev/null 2>&1 || rc=$?
test "$rc" = 2 || fail "missing command exited $rc, expected usage (2)"
rc=0; timeout 5 /usr/local/bin/entrypoint author task owner/repo '' >/dev/null 2>&1 || rc=$?
test "$rc" = 1 || fail "empty command ID exited $rc, expected the worker's 1"
jq -e '.projects["/workspace/repo"].hasTrustDialogAccepted' "$HOME/.claude.json" >/dev/null
test -f "$HOME/.claude/skills/kernel/SKILL.md" || fail "entrypoint did not seed skills"

echo "PASS: task image runs one worker with its tools and skills ($(claude --version))"
