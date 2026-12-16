#!/usr/bin/env bash
# rclaude-layout builds the Rex work layout once, leaves an existing session
# alone (built here or restored by the server), and never leaves a half-built
# one behind.
set -euo pipefail
script=$(cd "$(dirname "$0")/.." && pwd)/rclaude-layout.sh
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
mkdir -p "$tmp/bin" "$tmp/repo"
# A fake rex that records every call. `session inspect` answers from a
# marker file with Rex's own statuses (0 found, 3 not found); a command
# named in FAIL_ON fails; everything else succeeds silently.
cat > "$tmp/bin/rex" <<'REX'
#!/bin/sh
printf '%s\n' "$*" >> "$LOG"
case "$1 $2" in
  "session inspect") [ -e "$EXISTS" ] || exit 3 ;;
  *) [ "$1" != "${FAIL_ON:-}" ] ;;
esac
REX
chmod +x "$tmp/bin/rex"
export PATH="$tmp/bin:$PATH" LOG="$tmp/log" EXISTS="$tmp/exists"

bash "$script" docs "$tmp/repo" >/dev/null
grep -qx "session inspect work-docs" "$LOG"
grep -q "^new work-docs --window code --cwd $tmp/repo --shell=none -- bash -c nvim .; exec zsh\$" "$LOG"
grep -qx "block rename -s work-docs shell editor" "$LOG"
# The claude pane carries the session name into Remote Control.
grep -q "^split -s work-docs -b editor --ratio 40 --label claude --cwd $tmp/repo --shell=none -- bash -c claude --remote-control \"\$1\"; exec zsh claude-rc docs\$" "$LOG"
grep -qx "split -s work-docs -b claude --split below --ratio 40 --label term --cwd $tmp/repo" "$LOG"
grep -qx "focus -s work-docs editor" "$LOG"
! grep -q '^kill ' "$LOG"

# A second run finds the session and creates nothing.
touch "$EXISTS"
bash "$script" docs "$tmp/repo" >/dev/null
[ "$(grep -c '^new ' "$LOG")" = 1 ]
[ "$(grep -c '^split ' "$LOG")" = 2 ]

# No arguments: the default session, named after its start directory.
rm "$EXISTS" "$LOG"
bash "$script" >/dev/null
grep -q "^new work --window code --cwd /workspace " "$LOG"
grep -q "^split -s work -b editor --ratio 40 --label claude .* claude-rc workspace\$" "$LOG"

# A step that fails after the session exists takes the session with it, so
# the next run builds again instead of accepting a one-pane layout.
rm "$LOG"
rc=0
FAIL_ON=split bash "$script" docs "$tmp/repo" >/dev/null 2>&1 || rc=$?
[ "$rc" != 0 ]
grep -qx "kill work-docs" "$LOG"

# A failed focus after the layout is complete is cosmetic: the session
# stays and the run still succeeds, so the Mac wrapper opens the tunnel.
rm "$LOG"
FAIL_ON=focus bash "$script" docs "$tmp/repo" >/dev/null 2>&1
! grep -q '^kill ' "$LOG"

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
echo "PASS: rclaude-layout builds the work session once, respects an existing one and cleans up a failed build"
