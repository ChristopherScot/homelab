#!/usr/bin/env bash
# rclaude-layout builds the Rex work layout once and leaves an existing
# session alone, whether it was built here or restored by the server.
set -euo pipefail
script=$(cd "$(dirname "$0")/.." && pwd)/rclaude-layout.sh
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
mkdir -p "$tmp/bin" "$tmp/repo"
# A fake rex that records every call. `session inspect` answers from a
# marker file with Rex's own statuses (0 found, 3 not found); everything
# else succeeds silently.
cat > "$tmp/bin/rex" <<'REX'
#!/bin/sh
printf '%s\n' "$*" >> "$LOG"
case "$1 $2" in
  "session inspect") [ -e "$EXISTS" ] || exit 3 ;;
  *) exit 0 ;;
esac
REX
chmod +x "$tmp/bin/rex"
export PATH="$tmp/bin:$PATH" LOG="$tmp/log" EXISTS="$tmp/exists"

bash "$script" docs "$tmp/repo" >/dev/null
grep -qx "session inspect work-docs" "$LOG"
grep -q "^new work-docs --window code --cwd $tmp/repo --shell=none -- bash -c nvim .; exec zsh\$" "$LOG"
grep -qx "block rename -s work-docs editor" "$LOG"
# The claude pane carries the session name into Remote Control.
grep -q "^split -s work-docs --ratio 40 --label claude --cwd $tmp/repo --shell=none -- bash -c claude --remote-control \"\$1\"; exec zsh rc docs\$" "$LOG"
grep -qx "split -s work-docs --split below --ratio 40 --label term --cwd $tmp/repo" "$LOG"
grep -qx "focus -s work-docs editor" "$LOG"

# A second run finds the session and creates nothing.
touch "$EXISTS"
bash "$script" docs "$tmp/repo" >/dev/null
[ "$(grep -c '^new ' "$LOG")" = 1 ]
[ "$(grep -c '^split ' "$LOG")" = 2 ]

# No arguments: the default session, named after its start directory.
rm "$EXISTS" "$LOG"
bash "$script" >/dev/null
grep -q "^new work --window code --cwd /workspace " "$LOG"
grep -q "^split -s work --ratio 40 --label claude .* rc workspace\$" "$LOG"

# A server that is not answering (exit 4) stops the script before it
# builds anything, with that status.
rm "$LOG"
cat > "$tmp/bin/rex" <<'REX'
#!/bin/sh
printf '%s\n' "$*" >> "$LOG"
exit 4
REX
rc=0
bash "$script" >/dev/null 2>&1 || rc=$?
[ "$rc" = 4 ]
[ "$(grep -c '^new ' "$LOG")" = 0 ]
echo "PASS: rclaude-layout builds the work session once and respects an existing one"
