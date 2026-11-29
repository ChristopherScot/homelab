#!/usr/bin/env bash
# quality-repos.sh: rotation, time sharing, per-repo settings, skips.
set -uo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
fail=0
check() { if eval "$2"; then :; else echo "FAIL: $1"; fail=1; fi; }

cat > "$tmp/runner" <<'R'
#!/usr/bin/env bash
echo "$DESLOP_REPO $DESLOP_SOURCE $DESLOP_LANG $DESLOP_PROJECT_PATH $DESLOP_BRANCH_SLUG $DESLOP_STATE_DIR $DESLOP_REQUIRE_MAIN_RULESET $DESLOP_QUALITY_MAX_PRS $DESLOP_QUALITY_BUDGET_S $DESLOP_QUALITY_BUDGET_USD" >> "$CALLS"
case $DESLOP_REPO in */skipme) exit 78 ;; */broken) exit 1 ;; esac
exit 0
R
chmod +x "$tmp/runner"

run() {
  CALLS="$tmp/calls" DESLOP_RUNNER="$tmp/runner" DESLOP_QUALITY_STATE_ROOT="$tmp/state" \
    DESLOP_QUALITY_BUDGET_S=3600 DESLOP_QUALITY_BUDGET_USD=90 DESLOP_QUALITY_MIN_REPO_S=600 \
    DESLOP_QUALITY_REPOS="$1" bash "$HERE/quality-repos.sh" > "$tmp/out" 2>&1
}

: > "$tmp/calls"; run "o/a o/b o/c"; rc=$?
check "all repos run" '[ "$(wc -l < "$tmp/calls")" -eq 3 ]'
check "clean night exits 0" '[ "$rc" -eq 0 ]'
check "each repo is a go quality run at the root, one PR, ruleset required" \
  '! grep -v " quality go \. " "$tmp/calls" | grep -q . && awk "{ if (\$7 != 1 || \$8 != 1) bad=1 } END { exit bad }" "$tmp/calls"'
check "state and branch slug are per repo" 'grep -q "^o/b quality go \. b $tmp/state/b " "$tmp/calls"'
check "spend is split evenly" 'awk "{ if (\$10 != \"30.00\") bad=1 } END { exit bad }" "$tmp/calls"'
check "the first repo gets its share of the night" 'head -1 "$tmp/calls" | awk "{ exit !(\$9 == 1200) }"'
check "a repo that finishes early hands its time on" 'tail -1 "$tmp/calls" | awk "{ exit !(\$9 >= 1799) }"'
start=$(( 10#$(date +%j) % 3 )); want=$(echo a b c | cut -d" " -f$((start + 1)))
check "the starting repo rotates by day" 'head -1 "$tmp/calls" | grep -q "^o/$want "'

: > "$tmp/calls"; run "o/skipme o/ok"; rc=$?
check "a repo without a ruleset is skipped, not failed" '[ "$rc" -eq 0 ] && grep -q "1 skipped" "$tmp/out"'
: > "$tmp/calls"; run "o/broken o/ok"; rc=$?
check "a failed repo fails the night but the rest still run" '[ "$rc" -ne 0 ] && [ "$(wc -l < "$tmp/calls")" -eq 2 ]'
DESLOP_QUALITY_REPOS="" bash "$HERE/quality-repos.sh" >/dev/null 2>&1
check "an empty repo list refuses to run" '[ $? -ne 0 ]'

[ "$fail" -eq 0 ] && echo "test-quality-repos: ok"
exit "$fail"
