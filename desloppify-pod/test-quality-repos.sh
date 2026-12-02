#!/usr/bin/env bash
# quality-repos.sh: every repo each night, rotation, per-repo settings, skips.
set -uo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
fail=0
check() { if eval "$2"; then :; else echo "FAIL: $1"; fail=1; fi; }

cat > "$tmp/runner" <<'R'
#!/usr/bin/env bash
echo "$DESLOP_REPO $DESLOP_SOURCE $DESLOP_LANG $DESLOP_PROJECT_PATH $DESLOP_BRANCH_SLUG $DESLOP_STATE_DIR $DESLOP_REQUIRE_MAIN_RULESET $DESLOP_QUALITY_MAX_PRS $DESLOP_QUALITY_BUDGET_USD" >> "$CALLS"
case $DESLOP_REPO in */skipme) exit 78 ;; */locked) exit 75 ;; */broken) exit 1 ;; esac
exit 0
R
chmod +x "$tmp/runner"
mkdir -p "$tmp/venv/bin" && ln -sf "$(command -v python3)" "$tmp/venv/bin/python"
export DESLOPPIFY_VENV="$tmp/venv" DESLOP_LIB_DIR="$HERE"

run() {
  CALLS="$tmp/calls" DESLOP_RUNNER="$tmp/runner" DESLOP_QUALITY_STATE_ROOT="$tmp/state" \
    DESLOP_QUALITY_BUDGET_USD=90 \
    DESLOP_QUALITY_REPOS="$1" bash "$HERE/quality-repos.sh" > "$tmp/out" 2>&1
}

: > "$tmp/calls"; run "o/a o/b o/c"; rc=$?
check "all repos run" '[ "$(wc -l < "$tmp/calls")" -eq 3 ]'
check "clean night exits 0" '[ "$rc" -eq 0 ]'
check "each repo is a go quality run at the root, one PR, ruleset required" \
  '! grep -v " quality go \. " "$tmp/calls" | grep -q . && awk "{ if (\$7 != 1 || \$8 != 1) bad=1 } END { exit bad }" "$tmp/calls"'
check "state and branch slug are per repo" 'grep -q "^o/b quality go \. b $tmp/state/b " "$tmp/calls"'
check "spend is split evenly" 'awk "{ if (\$9 != \"30.00\") bad=1 } END { exit bad }" "$tmp/calls"'
start=$(( 10#$(date +%j) % 3 )); want=$(echo a b c | cut -d" " -f$((start + 1)))
check "the starting repo rotates by day" 'head -1 "$tmp/calls" | grep -q "^o/$want "'

: > "$tmp/calls"; run "o/skipme o/ok"; rc=$?
check "a repo without a ruleset is skipped, not failed" '[ "$rc" -eq 0 ] && grep -q "1 skipped" "$tmp/out"'
: > "$tmp/calls"; run "o/locked o/ok"; rc=$?
check "a repo another night holds is skipped with that reason, not failed" \
  '[ "$rc" -eq 0 ] && grep -q "1 skipped" "$tmp/out" && grep -q "quality_repo_skipped repo=o/locked reason=" "$tmp/out"'
: > "$tmp/calls"; run "o/broken o/ok"; rc=$?
check "a failed repo fails the night but the rest still run" '[ "$rc" -ne 0 ] && [ "$(wc -l < "$tmp/calls")" -eq 2 ]'
DESLOP_QUALITY_REPOS="" bash "$HERE/quality-repos.sh" >/dev/null 2>&1
check "an empty repo list refuses to run" '[ $? -ne 0 ]'

# Without a list, repos come from the GitHub token broker, sorted.
mkdir -p "$tmp/bin"
cat > "$tmp/bin/curl" <<'R'
#!/usr/bin/env bash
case "$*" in
  *--unix-socket*language=Go*http://broker/repos*) printf '%s\n' $FAKE_REPOS; [ -z "${FAKE_SKIPPED:-}" ] || printf '%s\n' "$FAKE_SKIPPED" ;;
  *) exit 22 ;;
esac
R
chmod +x "$tmp/bin/curl"
cat > "$tmp/runner2" <<'R'
#!/usr/bin/env bash
echo "$DESLOP_REPO" >> "$CALLS"
R
chmod +x "$tmp/runner2"
night() { # <repos the broker lists>
  : > "$tmp/calls"
  PATH="$tmp/bin:$PATH" FAKE_REPOS="$1" CALLS="$tmp/calls" DESLOP_RUNNER="$tmp/runner2" \
    DESLOP_QUALITY_STATE_ROOT="$tmp/state" DESLOP_GITHUB_BROKER="$tmp/sock" DESLOP_QUALITY_REPOS="" \
    bash "$HERE/quality-repos.sh" > "$tmp/out" 2>&1
}
FAKE_SKIPPED="# skipped o/z: main in o/z has no ruleset requiring a pull request" night "o/y o/x"
check "a repo the broker skipped is logged with its reason, not worked on" \
  'grep -q "quality_repos_skipped o/z: main in o/z has no ruleset" "$tmp/out" && ! grep -q "o/z" "$tmp/calls"'
FAKE_SKIPPED=$'# skipped o/w: RuntimeError: tool failed\n40A7:error:1E08 DECODER routines::unsupported\nit\'s broken' night "o/y o/x"
check "a reason that spills onto more lines is never read as repo names" \
  '[ "$(sort "$tmp/calls" | tr "\n" " ")" = "o/x o/y " ]'
night "o/y o/x"; rc=$?
check "the broker's repos are worked on" '[ "$rc" -eq 0 ] && grep -qx o/x "$tmp/calls" && grep -qx o/y "$tmp/calls"'

eleven="o/a o/b o/c o/d o/e o/f o/g o/h o/i o/j o/k"
night "$eleven"; rc=$?
check "every eligible repo is worked on each night, however many there are" \
  '[ "$rc" -eq 0 ] && [ "$(sort "$tmp/calls" | tr "\n" " ")" = "$(echo $eleven | tr " " "\n" | sort | tr "\n" " ")" ] && grep -q "eligible=11" "$tmp/out"'
want=$(echo $eleven | tr ' ' '\n' | sed -n "$(( (10#$(date +%j) % 11) + 1 ))p")
check "the starting repo moves on daily, through the sorted list" '[ "$(head -1 "$tmp/calls")" = "$want" ]'

forty=$(for n in $(seq -w 1 40); do printf 'o/r%s ' "$n"; done)
: > "$tmp/calls"
CALLS="$tmp/calls" DESLOP_RUNNER="$tmp/runner" DESLOP_QUALITY_STATE_ROOT="$tmp/state" DESLOP_QUALITY_BUDGET_USD=100 \
  DESLOP_QUALITY_REPOS="$forty" bash "$HERE/quality-repos.sh" > "$tmp/out" 2>&1; rc=$?
check "more repos than the spend covers: a night takes as many as get the least a task needs" \
  '[ "$rc" -eq 0 ] && [ "$(wc -l < "$tmp/calls")" -eq 33 ] && grep -q "eligible=40 tonight=33" "$tmp/out"'
check "and each of them gets at least that" 'awk "{ if (\$9 + 0 < 3) bad=1 } END { exit bad }" "$tmp/calls"'
CALLS="$tmp/calls" DESLOP_RUNNER="$tmp/runner" DESLOP_QUALITY_STATE_ROOT="$tmp/state" DESLOP_QUALITY_BUDGET_USD=2 \
  DESLOP_QUALITY_REPOS="o/a" bash "$HERE/quality-repos.sh" > "$tmp/out" 2>&1; rc=$?
check "a spend budget too small for any task fails the night rather than doing nothing quietly" '[ "$rc" -ne 0 ]'

: > "$tmp/calls"
CALLS="$tmp/calls" DESLOP_RUNNER="$tmp/runner2" DESLOP_QUALITY_STATE_ROOT="$tmp/state" \
  DESLOP_QUALITY_REPOS="o/a o/b, o/c" bash "$HERE/quality-repos.sh" > "$tmp/out" 2>&1
check "a malformed entry in a given list is reported, not silently dropped" \
  'grep -q "quality_repos_dropped token=o/b," "$tmp/out" && ! grep -qx "o/b," "$tmp/calls"'

PATH="$tmp/bin:$PATH" FAKE_REPOS="" DESLOP_RUNNER="$tmp/runner2" DESLOP_GITHUB_BROKER="$tmp/sock" \
  DESLOP_QUALITY_REPOS="" bash "$HERE/quality-repos.sh" >/dev/null 2>&1
check "an empty discovery fails the night" '[ $? -ne 0 ]'
PATH="$tmp/bin:$PATH" DESLOP_RUNNER="$tmp/runner2" DESLOP_GITHUB_BROKER="$tmp/sock" DESLOP_LANG=ts \
  DESLOP_QUALITY_REPOS="" bash "$HERE/quality-repos.sh" >/dev/null 2>&1
check "a broker that refuses fails the night rather than running nothing quietly" '[ $? -ne 0 ]'

# The JWT the token tool signs verifies against the app's public key.
if command -v openssl >/dev/null; then
  mkdir -p "$tmp/app"
  openssl genrsa -out "$tmp/app/private_key" 2048 2>/dev/null
  echo 12345 > "$tmp/app/app_id"
  jwt=$(bash "$HERE/github-app-token" "$tmp/app" jwt)
  IFS=. read -r h p s <<<"$jwt"
  unb64() { local v=$(tr '_-' '/+' <<<"$1"); while [ $(( ${#v} % 4 )) -ne 0 ]; do v="$v="; done; openssl base64 -d -A <<<"$v"; }
  openssl rsa -in "$tmp/app/private_key" -pubout -out "$tmp/pub" 2>/dev/null
  unb64 "$s" > "$tmp/sig"
  check "the JWT is RS256-signed by the app's key" 'printf "%s.%s" "$h" "$p" | openssl dgst -sha256 -verify "$tmp/pub" -signature "$tmp/sig" >/dev/null'
  check "the JWT names the app and expires within ten minutes" \
    'unb64 "$p" | jq -e ".iss == \"12345\" and (.exp - .iat) <= 600" >/dev/null'
fi

[ "$fail" -eq 0 ] && echo "test-quality-repos: ok"
exit "$fail"
