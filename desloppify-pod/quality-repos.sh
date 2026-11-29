#!/usr/bin/env bash
# Runs the quality source over several repos in one night, one PR at most
# per repo. The night's time is shared between the repos still to run, so a
# repo that finishes early or is skipped hands its time to the rest, and the
# starting repo rotates daily so the same one is not always squeezed.
#
#   DESLOP_QUALITY_REPOS     space-separated owner/name list (required)
#   DESLOP_LANG              language of every repo in the list (default go)
#   DESLOP_QUALITY_BUDGET_S  the whole night's time (default 12600)
#   DESLOP_QUALITY_BUDGET_USD the whole night's spend (default 100)
#   DESLOP_QUALITY_STATE_ROOT one state directory per repo is made under it
set -uo pipefail

read -r -a repos <<<"${DESLOP_QUALITY_REPOS:-}"
if [ "${#repos[@]}" -eq 0 ]; then
  echo "FATAL: DESLOP_QUALITY_REPOS is empty" >&2
  exit 1
fi

runner="${DESLOP_RUNNER:-/usr/local/bin/nightly-desloppify.sh}"
state_root="${DESLOP_QUALITY_STATE_ROOT:-/workspace/.quality-state}"
budget_s="${DESLOP_QUALITY_BUDGET_S:-12600}"
budget_usd="${DESLOP_QUALITY_BUDGET_USD:-100}"
min_share_s="${DESLOP_QUALITY_MIN_REPO_S:-1200}"
count=${#repos[@]}
start=$(( 10#$(date +%j) % count ))
began=$(date +%s)
usd_share=$(awk -v t="$budget_usd" -v n="$count" 'BEGIN { printf "%.2f", t / n }')

failed=0 skipped=0
for ((i = 0; i < count; i++)); do
  repo=${repos[$(( (start + i) % count ))]}
  name=${repo##*/}
  left=$(( budget_s - ($(date +%s) - began) ))
  share=$(( left / (count - i) ))
  if [ "$share" -lt "$min_share_s" ]; then
    echo "quality_repos_stop repo=$repo reason=\"${share}s left for it, under ${min_share_s}s\""
    break
  fi
  echo "quality_repo_start repo=$repo budget_s=$share budget_usd=$usd_share $(date -Is)"
  DESLOP_SOURCE=quality \
  DESLOP_REPO="$repo" \
  DESLOP_LANG="${DESLOP_LANG:-go}" \
  DESLOP_PROJECT_PATH=. \
  DESLOP_BRANCH_SLUG="$name" \
  DESLOP_STATE_DIR="$state_root/$name" \
  DESLOP_REQUIRE_MAIN_RULESET=1 \
  DESLOP_QUALITY_MAX_PRS=1 \
  DESLOP_QUALITY_BUDGET_S="$share" \
  DESLOP_QUALITY_BUDGET_USD="$usd_share" \
    "$runner"
  rc=$?
  case $rc in
    0) ;;
    78) skipped=$((skipped + 1)) ;;
    *) failed=$((failed + 1)) ;;
  esac
  echo "quality_repo_done repo=$repo rc=$rc log=$state_root/$name/quality-$(date +%Y%m%d).log"
done
echo "=== quality repos complete ($failed failed, $skipped skipped, of $count) $(date -Is) ==="
[ "$failed" -eq 0 ]
