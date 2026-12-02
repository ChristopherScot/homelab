#!/usr/bin/env bash
# Runs the quality source over every eligible repo in one night, one PR at
# most per repo. The starting repo moves on by one each day, so no repo is
# always first. The night's spend is split evenly between the repos.
#
#   DESLOP_QUALITY_REPOS     space-separated owner/name list; without one, the
#                            GitHub token broker's eligible repos in DESLOP_LANG
#   DESLOP_GITHUB_BROKER     the broker's unix socket
#   DESLOP_LANG              language of every repo in the list (default go)
#   DESLOP_QUALITY_BUDGET_USD the whole night's spend (default 100)
#   DESLOP_QUALITY_STATE_ROOT one state directory per repo is made under it
set -uo pipefail

broker="${DESLOP_GITHUB_BROKER:-}"
declare -A LANGUAGE_NAMES=([go]=Go [ts]=TypeScript)
language="${DESLOP_LANG:-go}"

repo_list="${DESLOP_QUALITY_REPOS:-}"
if [ -z "$repo_list" ] && [ -n "$broker" ]; then
  if ! repo_list=$(curl -fsS --max-time 1800 --unix-socket "$broker" --get \
         --data-urlencode "language=${LANGUAGE_NAMES[$language]}" http://broker/repos); then
    echo "FATAL: could not list repositories from the GitHub token broker" >&2
    exit 1
  fi
fi
while IFS= read -r skipped; do
  echo "quality_repos_skipped ${skipped#\# skipped }"
done < <(grep '^# skipped ' <<<"$repo_list")
REPO_NAME='^[A-Za-z0-9-]+/[A-Za-z0-9_.-]+$'
tokens=$(grep -v '^#' <<<"$repo_list" | tr -s ' \t' '\n' | grep -v '^$')
while IFS= read -r dropped; do
  echo "quality_repos_dropped token=$dropped"
done < <(grep -vE "$REPO_NAME" <<<"$tokens")
read -r -a repos <<<"$(grep -E "$REPO_NAME" <<<"$tokens" | sort -u | tr '\n' ' ')"
if [ "${#repos[@]}" -eq 0 ]; then
  echo "FATAL: no repositories to work on" >&2
  exit 1
fi

runner="${DESLOP_RUNNER:-/usr/local/bin/nightly-desloppify.sh}"
state_root="${DESLOP_QUALITY_STATE_ROOT:-/workspace/.quality-state}"
budget_usd="${DESLOP_QUALITY_BUDGET_USD:-100}"
count=${#repos[@]}
start=$(( 10#$(date +%j) % count ))
usd_share=$(awk -v t="$budget_usd" -v n="$count" 'BEGIN { printf "%.2f", t / n }')
echo "quality_repos_night eligible=$count language=$language"

failed=0 skipped=0 attempted=0
for ((i = 0; i < count; i++)); do
  repo=${repos[$(( (start + i) % count ))]}
  name=${repo##*/}
  echo "quality_repo_start repo=$repo budget_usd=$usd_share $(date -Is)"
  attempted=$((attempted + 1))
  DESLOP_SOURCE=quality \
  DESLOP_REPO="$repo" \
  DESLOP_LANG="$language" \
  DESLOP_PROJECT_PATH=. \
  DESLOP_BRANCH_SLUG="$name" \
  DESLOP_STATE_DIR="$state_root/$name" \
  DESLOP_REQUIRE_MAIN_RULESET=1 \
  DESLOP_QUALITY_MAX_PRS=1 \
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
echo "=== quality repos complete ($attempted attempted, $failed failed, $skipped skipped, of $count eligible) $(date -Is) ==="
[ "$failed" -eq 0 ] && [ "$attempted" -gt 0 ]
