#!/usr/bin/env bash
# check_github_access: a token GitHub rejects stops the run at startup, saying why.
set -uo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
fail=0
check() { if eval "$2"; then :; else echo "FAIL: $1"; fail=1; fi; }

awk '/^check_github_access\(\) \{/,/^\}/' "$HERE/nightly-desloppify.sh" > "$tmp/fn.sh"
check "the function can be found" '[ -s "$tmp/fn.sh" ]'
mkdir -p "$tmp/bin"
cat > "$tmp/bin/gh" <<'G'
#!/usr/bin/env bash
[ -n "${GH_REJECTS:-}" ] && { echo '{"message":"Bad credentials","documentation_url":"https://docs.github.com"}'; echo "gh: Bad credentials (HTTP 401)" >&2; exit 1; }
echo o/x
G
chmod +x "$tmp/bin/gh"

run() { ( PATH="$tmp/bin:$PATH"; REPO=o/x; . "$tmp/fn.sh"; check_github_access > "$tmp/out" 2>&1; echo $? ) }

check "a working token passes" '[ "$(run)" = 0 ]'
check "a rejected token stops the run with GitHub's reason" \
  '[ "$(GH_REJECTS=1 run)" = 1 ] && grep -q "Bad credentials (HTTP 401)" "$tmp/out"'
check "gh's response body is not dumped into the log" \
  '! GH_REJECTS=1 run >/dev/null; ! grep -q "documentation_url" "$tmp/out"'

[ "$fail" -eq 0 ] && echo "test-github-access: ok"
exit "$fail"
