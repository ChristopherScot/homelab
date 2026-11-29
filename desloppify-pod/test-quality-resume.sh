#!/usr/bin/env bash
# A quality night killed after its agent committed, but before the gate,
# leaves an unpushed top branch holding an ungated commit. The next night
# resumes that branch; this pins that the commit is discarded before
# tonight's base is taken, so nothing ungated can ride along into a PR.
set -uo pipefail
fail=0
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

mkdir -p "$tmp/venv/bin"
ln -s "$(command -v python3)" "$tmp/venv/bin/python"
export DESLOPPIFY_VENV="$tmp/venv"

git init -q --bare "$tmp/origin.git"
git init -q -b main "$tmp/app"
dir="$tmp/app"
git -C "$dir" config user.email t@example.com
git -C "$dir" config user.name t
git -C "$dir" remote add origin "$tmp/origin.git"
echo base > "$dir/f"; git -C "$dir" add f; git -C "$dir" commit -qm base
git -C "$dir" push -q origin main:quality-eval
git -C "$dir" fetch -q origin

git -C "$dir" checkout -q -b quality/webapp-1
echo gated > "$dir/f"; git -C "$dir" commit -qam "night 1, gated and submitted"
git -C "$dir" checkout -q -b quality/webapp-2
echo ungated > "$dir/f"; git -C "$dir" commit -qam "night 2, killed before its gate"
echo stray > "$dir/untracked"

SOURCE_STATE="$tmp/state"; mkdir -p "$SOURCE_STATE"
HERE="$here"; INTEGRATION_BRANCH=quality-eval; branch=quality/webapp-2
# shellcheck source=quality-steps.sh
. "$here/quality-steps.sh"
cat > "$QUALITY_PENDING" <<'EOF'
{"category": "dead-exports", "findings": [{"id": "e1", "detector": "fallow",
 "category": "dead-exports", "path": "projects/webapp/src/a.ts", "line": 1,
 "message": "unused export", "weight": 0, "files": [], "rule": ""}]}
EOF

stack='{"branches":[{"name":"quality/webapp-1","pr":201},{"name":"quality/webapp-2","isCurrent":true}]}'
quality_reset_resumed "$stack" >/dev/null || { echo "FAIL: reset returned non-zero"; fail=1; }

[ "$(git -C "$dir" rev-parse HEAD)" = "$(git -C "$dir" rev-parse quality/webapp-1)" ] \
  || { echo "FAIL: the resumed branch was not reset to its stack parent"; fail=1; }
[ "$(cat "$dir/f")" = gated ] || { echo "FAIL: the ungated change survived"; fail=1; }
[ ! -e "$dir/untracked" ] || { echo "FAIL: the interrupted night's untracked files survived"; fail=1; }
[ ! -e "$QUALITY_PENDING" ] || { echo "FAIL: the pending task was not cleared"; fail=1; }

outcome=$(jq -r '.history[-1].outcome' "$QUALITY_LEDGER" 2>/dev/null)
[ "$outcome" = interrupted ] || { echo "FAIL: the lost night was recorded as [$outcome], not interrupted"; fail=1; }
[ "$(jq -r '[.findings[] | select(.status == "failed" or (.attempts // 0) > 0)] | length' "$QUALITY_LEDGER" 2>/dev/null)" = 0 ] \
  || { echo "FAIL: an interrupted night charged its findings an attempt"; fail=1; }
[ "$(jq -r '[.findings[] | select(has("tried_in"))] | length' "$QUALITY_LEDGER" 2>/dev/null)" = 0 ] \
  || { echo "FAIL: recovering a killed run marked its findings as tried tonight"; fail=1; }
[ "$(jq -r '.findings | length' "$QUALITY_LEDGER" 2>/dev/null)" = 0 ] \
  || { echo "FAIL: a killed run counted toward parking its findings; only an inconclusive gate may"; fail=1; }
[ "$(jq -r '.history[-1].outcome' "$QUALITY_LEDGER" 2>/dev/null)" = interrupted ] \
  || { echo "FAIL: the killed night must still be in the history, so the category rotates"; fail=1; }

git -C "$dir" checkout -q -B quality/webapp-3 origin/quality-eval
echo ungated > "$dir/f"; git -C "$dir" commit -qam "only branch, killed before its gate"
quality_reset_resumed '{"branches":[{"name":"quality/webapp-3","isCurrent":true}]}' >/dev/null
[ "$(git -C "$dir" rev-parse HEAD)" = "$(git -C "$dir" rev-parse origin/quality-eval)" ] \
  || { echo "FAIL: a lone resumed branch was not reset to the trunk"; fail=1; }

[ "$fail" -eq 0 ] && echo "PASS - a resumed quality branch drops ungated work, resets to its parent, and records the lost night without charging an attempt"
exit "$fail"
