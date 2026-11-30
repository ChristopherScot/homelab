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

# With a GitHub App: repos come from the installation, each run mints its own token.
cat > "$tmp/tool" <<'R'
#!/usr/bin/env bash
[ "$2" = repos ] && [ "$3" = Go ] && printf 'o/x\no/y\n' && exit 0
exit 1
R
chmod +x "$tmp/tool"
cat > "$tmp/runner2" <<'R'
#!/usr/bin/env bash
echo "$DESLOP_REPO|$DESLOP_GIT_TOKEN_CMD" >> "$CALLS"
R
chmod +x "$tmp/runner2"
: > "$tmp/calls"
CALLS="$tmp/calls" DESLOP_RUNNER="$tmp/runner2" DESLOP_QUALITY_STATE_ROOT="$tmp/state" \
  DESLOP_GITHUB_APP_DIR="$tmp/app dir" DESLOP_APP_TOKEN_TOOL="$tmp/tool" DESLOP_QUALITY_REPOS="" \
  DESLOP_QUALITY_BUDGET_S=3600 DESLOP_QUALITY_MIN_REPO_S=600 bash "$HERE/quality-repos.sh" > "$tmp/out" 2>&1
check "the app's Go repos are discovered" 'grep -q "^o/x|" "$tmp/calls" && grep -q "^o/y|" "$tmp/calls"'
: > "$tmp/calls2"
CALLS="$tmp/calls2" DESLOP_RUNNER="$tmp/runner2" DESLOP_QUALITY_STATE_ROOT="$tmp/state" \
  DESLOP_GITHUB_APP_DIR="$tmp/app dir" DESLOP_APP_TOKEN_TOOL="$tmp/tool" DESLOP_QUALITY_REPOS="" \
  DESLOP_QUALITY_EXCLUDE="o/y" DESLOP_QUALITY_BUDGET_S=3600 DESLOP_QUALITY_MIN_REPO_S=600 \
  bash "$HERE/quality-repos.sh" >/dev/null 2>&1
check "an excluded repo is never worked on" 'grep -q "^o/x|" "$tmp/calls2" && ! grep -q "^o/y|" "$tmp/calls2"'
check "each run gets a token command scoped to its own repo" \
  'grep -q "^o/x|.*token o/x$" "$tmp/calls" && grep -q "^o/y|.*token o/y$" "$tmp/calls"'
cmd=$(grep "^o/x|" "$tmp/calls" | cut -d"|" -f2)
check "the token command survives a path with spaces" '[ "$(bash -c "printf %s\\\\n $cmd" | sed -n 2p)" = "$tmp/app dir" ]'
: > "$tmp/calls"
CALLS="$tmp/calls" DESLOP_RUNNER="$tmp/runner2" DESLOP_QUALITY_STATE_ROOT="$tmp/state" \
  DESLOP_GITHUB_APP_DIR="$tmp/app" DESLOP_APP_TOKEN_TOOL=/bin/false DESLOP_QUALITY_REPOS="" \
  bash "$HERE/quality-repos.sh" >/dev/null 2>&1
check "a failed discovery fails the night rather than running nothing quietly" '[ $? -ne 0 ] && [ ! -s "$tmp/calls" ]'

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
