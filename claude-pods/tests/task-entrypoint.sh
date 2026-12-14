#!/usr/bin/env bash
# The Job must deliver signals directly to the worker and preserve its result.
set -euo pipefail
script=$(cd "$(dirname "$0")/.." && pwd)/task/entrypoint.sh
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
export HOME="$tmp/home" TASK_SKILLS_DIR="$tmp/skills" TASK_WORKSPACE="$tmp/workspace"
export PATH="$tmp/bin:$PATH"
mkdir -p "$tmp/bin" "$HOME/.claude/skills" "$TASK_SKILLS_DIR/kernel" "$TASK_WORKSPACE"
echo reference > "$HOME/.claude/skills/reference"
echo kernel > "$TASK_SKILLS_DIR/kernel/SKILL.md"
cat > "$tmp/bin/kaneo-worker" <<'WORKER'
#!/bin/sh
echo "$$" > "$HOME/pid"
printf '%s\n' "$@" > "$HOME/args"
exit 17
WORKER
chmod +x "$tmp/bin/kaneo-worker"

args=(author 'task id' owner/commanded cmd1)
bash "$script" "${args[@]}" &
pid=$!
rc=0
wait "$pid" || rc=$?
[[ $rc == 17 && $(cat "$HOME/pid") == "$pid" ]]
diff -u <(printf '%s\n' "${args[@]}") "$HOME/args"
jq -e --arg dir "$TASK_WORKSPACE/commanded" '.projects[$dir].hasTrustDialogAccepted' "$HOME/.claude.json" >/dev/null
grep -qx reference "$HOME/.claude/skills/reference"
grep -qx kernel "$HOME/.claude/skills/kernel/SKILL.md"

# No one is attached to answer a trust prompt or repair missing skills.
rm "$HOME/pid" "$HOME/.claude.json"
mkdir "$HOME/.claude.json"
if bash "$script" "${args[@]}" 2>/dev/null || [[ -e "$HOME/pid" ]]; then
  echo "worker started without trust settings" >&2
  exit 1
fi
rmdir "$HOME/.claude.json"
if TASK_SKILLS_DIR="$tmp/missing" bash "$script" "${args[@]}" 2>/dev/null || [[ -e "$HOME/pid" ]]; then
  echo "worker started without image skills" >&2
  exit 1
fi
echo "PASS: Job startup preserves the worker PID, arguments, skills and exit status"
