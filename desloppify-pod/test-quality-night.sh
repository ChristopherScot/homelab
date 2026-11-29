#!/usr/bin/env bash
# Drives the real quality_night loop with the night's steps stubbed, so the
# loop's own control flow - stop at the PR cap, honour the attempt cap and
# the spend budget, stack a branch only between PRs - is what is tested.
set -uo pipefail
fail=0
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
mkdir -p "$tmp/venv/bin"
ln -s "$(command -v python3)" "$tmp/venv/bin/python"
export DESLOPPIFY_VENV="$tmp/venv"

run_night() { # <publish pattern, one char per task: P published, R refused> <cost per task>
  (
    SOURCE_STATE="$tmp/state"; STATE_DIR="$tmp/state"; mkdir -p "$STATE_DIR"
    HERE="$here"; BRANCH_PREFIX=quality; branch=quality/webapp-0; dir="$tmp"
    pattern=$1 cost=$2 n=0
    : > "$tmp/stacked"
    # shellcheck source=quality-steps.sh
    . "$here/quality-steps.sh"
    quality_prepare() { QUALITY_IDLE=""; QUALITY_TASK=t; QUALITY_CATEGORY=c; }
    run_agent() { printf '{"cost_usd": %s}' "$cost" > "$report"; }
    quality_publish() {
      QUALITY_PUBLISHED=0
      [ "${pattern:$n:1}" = P ] && QUALITY_PUBLISHED=1
      n=$((n + 1))
    }
    quality_next_branch() { echo x >> "$tmp/stacked"; }
    quality_night 2>/dev/null | grep -E 'quality_night_stop|=== nightly'
    echo "stacked=$(wc -l < "$tmp/stacked" | tr -d ' ')"
  )
}

out=$(run_night PRPPPP 3)
echo "$out" | grep -q 'published=3 attempted=4' || { echo "FAIL: did not stop at 3 PRs"; echo "$out"; fail=1; }
echo "$out" | grep -q 'stacked=2' || { echo "FAIL: a branch is stacked between PRs only, not after the last"; echo "$out"; fail=1; }

out=$(run_night RRRRRRRRRRRR 1)
echo "$out" | grep -q 'published=0 attempted=8' || { echo "FAIL: refusals did not stop at the attempt cap"; echo "$out"; fail=1; }

out=$(run_night RRRRRRRR 40)
echo "$out" | grep -q 'attempted=3' && echo "$out" | grep -q 'budget' || { echo "FAIL: did not stop on the spend budget"; echo "$out"; fail=1; }

[ "$fail" -eq 0 ] && echo "PASS - the night stops at 3 PRs, the attempt cap and the spend budget, and stacks only between PRs"
exit "$fail"
