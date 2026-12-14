#!/usr/bin/env bash
# Keep the tools shared by the interactive and task images in sync.
set -uo pipefail
here=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
fail=0

pins() { grep -oE '^ARG [A-Z0-9_]+=[^ ]+' "$1" | sed 's/^ARG //' | sort; }
shared=$(comm -12 <(pins "$here/Dockerfile" | cut -d= -f1) <(pins "$here/task/Dockerfile" | cut -d= -f1))
[ -n "$shared" ] || { echo "FAIL: the two Dockerfiles share no toolchain ARG pins; expected at least GO_VERSION and CLAUDE_CODE_VERSION"; exit 1; }

for name in $shared; do
  a=$(pins "$here/Dockerfile" | grep "^$name=" | cut -d= -f2-)
  b=$(pins "$here/task/Dockerfile" | grep "^$name=" | cut -d= -f2-)
  if [ "$a" != "$b" ]; then
    echo "FAIL: $name is $a in claude-pods/Dockerfile but $b in claude-pods/task/Dockerfile"
    fail=1
  fi
done

[ "$fail" -eq 0 ] && echo "PASS: every toolchain ARG pin shared by the two Dockerfiles matches ($(echo "$shared" | tr '\n' ' '))"
exit "$fail"
