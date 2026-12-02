#!/usr/bin/env bash
# A second night on the same state directory refuses to start while the first
# holds it, and nothing a night leaves running holds it after the night ends.
set -uo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
tmp=$(mktemp -d); trap 'kill "${holder:-}" 2>/dev/null; rm -rf "$tmp"' EXIT
fail=0
check() { if eval "$2"; then :; else echo "FAIL: $1"; fail=1; fi; }

if ! command -v flock >/dev/null; then
  echo "test-night-lock: SKIPPED: no flock here"
  exit 1
fi
mkdir -p "$tmp/state" "$tmp/work"
night() {
  DESLOP_SOURCE=desloppify DESLOP_STATE_DIR="$tmp/state" DESLOP_WORK_ROOT="$tmp/work" \
    timeout 20 bash "$HERE/nightly-desloppify.sh" > "$tmp/out" 2>&1
  echo $?
}

( exec 7>"$tmp/state/.night.lock"; flock -n 7 && exec sleep 30 ) &
holder=$!
sleep 1
check "a night already running keeps a second one out, saying why" \
  '[ "$(night)" = 75 ] && grep -q "another night already holds" "$tmp/out"'
check "a night started with the lock marker already set still has to take the lock" \
  '[ "$(DESLOP_NIGHT_LOCKED=1 night)" = 75 ]'
kill "$holder"; wait "$holder" 2>/dev/null
check "a night that has ended leaves no lock behind" '[ "$(night)" != 75 ]'

mkdir -p "$tmp/bin"
cat > "$tmp/bin/touch" <<T
#!/usr/bin/env bash
( exec sleep 30 ) &
echo \$! >> "$tmp/children"
exec $(command -v touch) "\$@"
T
chmod +x "$tmp/bin/touch"
PATH="$tmp/bin:$PATH" night >/dev/null
check "the night really left a process behind" '[ -s "$tmp/children" ] && kill -0 "$(head -1 "$tmp/children")"'
check "a process a night leaves behind does not keep the next night out" '[ "$(night)" != 75 ]'
xargs kill < "$tmp/children" 2>/dev/null

[ "$fail" -eq 0 ] && echo "test-night-lock: ok"
exit "$fail"
