#!/usr/bin/env bash
# refresh_github_token: a fresh broker token re-points the clone; a refusal is fatal; a PAT file still works.
set -uo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
fail=0
check() { if eval "$2"; then :; else echo "FAIL: $1"; fail=1; fi; }

awk '/^refresh_github_token\(\) \{/,/^\}/' "$HERE/nightly-desloppify.sh" > "$tmp/fn.sh"
check "the function can be found" '[ -s "$tmp/fn.sh" ]'
mkdir -p "$tmp/bin"
cat > "$tmp/bin/curl" <<'R'
#!/usr/bin/env bash
[ -n "${BROKER_DOWN:-}" ] && { echo "curl: (22) The requested URL returned error: 403" >&2; exit 22; }
case "$*" in *--unix-socket*repo=o/x*http://broker/token*) printf 'tok-%s' "$RANDOM" ;; *) exit 22 ;; esac
R
chmod +x "$tmp/bin/curl"
git init -q "$tmp/clone" && git -C "$tmp/clone" remote add origin https://example.invalid/old.git

run() { # prints the remote URL after a refresh, or the failure
  ( PATH="$tmp/bin:$PATH"; REPO=o/x; dir="$tmp/clone"; . "$tmp/fn.sh"
    refresh_github_token > "$tmp/out" 2>&1 || { echo "rc=1"; exit 0; }
    echo "token=$GH_TOKEN url=$(git -C "$dir" remote get-url origin)" )
}

out=$(DESLOP_GITHUB_BROKER="$tmp/sock" run)
check "a broker token is used and the clone's remote points at it" \
  '[[ "$out" =~ ^token=(tok-[0-9]+)\ url=https://x-access-token:(tok-[0-9]+)@github.com/o/x.git$ ]] && [ "${BASH_REMATCH[1]}" = "${BASH_REMATCH[2]}" ]'
check "the token is not written to the log" '! grep -q tok- "$tmp/out"'
out=$(DESLOP_GITHUB_BROKER="$tmp/sock" BROKER_DOWN=1 run)
check "a refused or unreachable broker is fatal" '[ "$out" = rc=1 ] && grep -q "FATAL: no GitHub token" "$tmp/out"'
printf 'pat-123' > "$tmp/token"
out=$(DESLOP_GIT_TOKEN_FILE="$tmp/token" run)
check "without a broker, the token file is read as before" '[ "$out" = "token=pat-123 url=https://x-access-token:pat-123@github.com/o/x.git" ]'

[ "$fail" -eq 0 ] && echo "test-token-refresh: ok"
exit "$fail"
