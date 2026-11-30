#!/usr/bin/env bash
# quality_check_project: a Go repo without a root module is skipped (78), a repo without main fails.
set -uo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
fail=0
check() { if eval "$2"; then :; else echo "FAIL: $1"; fail=1; fi; }

repo() { # <name> <files...>: a clone whose origin/main holds those files
  git init -q --bare "$tmp/$1.git"
  git clone -q "$tmp/$1.git" "$tmp/$1" 2>/dev/null
  shift_name=$1; shift
  for f in "$@"; do mkdir -p "$tmp/$shift_name/$(dirname "$f")"; echo x > "$tmp/$shift_name/$f"; done
  if [ $# -gt 0 ]; then
    git -C "$tmp/$shift_name" add -A && git -C "$tmp/$shift_name" -c user.email=t@t -c user.name=t commit -qm c
    git -C "$tmp/$shift_name" push -q origin HEAD:main
  fi
  git -C "$tmp/$shift_name" fetch -q origin
}
run() { # <dir> <lang> <project>
  ( SOURCE_STATE="$tmp/state" STATE_DIR="$tmp/state" HERE="$HERE" REPO=o/x dir="$1" \
      QUALITY_LANG="$2" PROJECT_PATH="$3"
    . "$HERE/quality-steps.sh"
    quality_check_project >/dev/null; echo $? )
}

repo rooted go.mod main.go
repo multi lambdas/a/go.mod shared/go.mod
repo empty
check "a Go repo with a root go.mod is worked on" '[ "$(run "$tmp/rooted" go .)" = 0 ]'
check "a Go repo without one is skipped, not failed" '[ "$(run "$tmp/multi" go .)" = 78 ]'
check "a project path is honoured" '[ "$(run "$tmp/multi" go shared)" = 0 ]'
check "a repo with no main fails rather than being skipped" '[ "$(run "$tmp/empty" go .)" = 1 ]'
check "a TypeScript project is never checked for a go.mod" '[ "$(run "$tmp/multi" ts projects/webapp)" = 0 ]'

[ "$fail" -eq 0 ] && echo "test-quality-project: ok"
exit "$fail"
