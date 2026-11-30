#!/usr/bin/env bash
# Runs the quality source over several repos in one night, one PR at most
# per repo. A night takes as many repos as its budget gives each the least
# time one task and its gate need (quality.py min-task-seconds), and the window moves on by that many repos each
# day, so a long list is covered over several nights. The night's time is
# shared between the repos still to run, so a repo that finishes early or is
# skipped hands its time to the rest.
#
#   DESLOP_QUALITY_REPOS     space-separated owner/name list; without one, the
#                            GitHub token broker's eligible repos in DESLOP_LANG
#   DESLOP_GITHUB_BROKER     the broker's unix socket
#   DESLOP_LANG              language of every repo in the list (default go)
#   DESLOP_QUALITY_BUDGET_S  the whole night's time (default 12600)
#   DESLOP_QUALITY_BUDGET_USD the whole night's spend (default 100)
#   DESLOP_QUALITY_STATE_ROOT one state directory per repo is made under it
set -uo pipefail

broker="${DESLOP_GITHUB_BROKER:-}"
declare -A LANGUAGE_NAMES=([go]=Go [ts]=TypeScript)
language="${DESLOP_LANG:-go}"

began=$(date +%s)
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
budget_s="${DESLOP_QUALITY_BUDGET_S:-12600}"
budget_usd="${DESLOP_QUALITY_BUDGET_USD:-100}"
setup_s="${DESLOP_QUALITY_SETUP_S:-60}"
if [ -n "${DESLOP_QUALITY_MIN_REPO_S:-}" ]; then
  min_share_s=$DESLOP_QUALITY_MIN_REPO_S
else
  min_task_s=$("${DESLOPPIFY_VENV:-/opt/desloppify-venv}/bin/python" \
    "${DESLOP_LIB_DIR:-/usr/local/share/desloppify-pod}/quality.py" min-task-seconds --lang "$language")
  if ! [[ "$min_task_s" =~ ^[0-9]+$ ]] || [ "$min_task_s" -lt 1 ]; then
    echo "FATAL: could not work out the least time a repo needs" >&2
    exit 1
  fi
  min_share_s=$(( min_task_s + setup_s ))
fi
count=${#repos[@]}
left_after_discovery=$(( budget_s - ($(date +%s) - began) ))
tonight=$(( left_after_discovery / min_share_s ))
[ "$tonight" -gt "$count" ] && tonight=$count
if [ "$tonight" -lt 1 ]; then
  echo "FATAL: ${left_after_discovery}s left of a ${budget_s}s night cannot give any repo ${min_share_s}s" >&2
  exit 1
fi
day=$(( 10#$(date +%j) ))
if [ "$tonight" -lt "$count" ]; then
  start=$(( (day * tonight) % count ))
else
  start=$(( day % count ))
fi
usd_share=$(awk -v t="$budget_usd" -v n="$tonight" 'BEGIN { printf "%.2f", t / n }')
echo "quality_repos_night eligible=$count tonight=$tonight language=$language"

failed=0 skipped=0 attempted=0
for ((i = 0; i < tonight; i++)); do
  repo=${repos[$(( (start + i) % count ))]}
  name=${repo##*/}
  if [ "$i" -eq 0 ]; then
    left=$left_after_discovery
  else
    left=$(( budget_s - ($(date +%s) - began) ))
  fi
  share=$(( left / (tonight - i) ))
  if [ "$share" -lt "$min_share_s" ]; then
    echo "quality_repos_stop repo=$repo reason=\"${share}s left for it, under ${min_share_s}s\""
    break
  fi
  echo "quality_repo_start repo=$repo budget_s=$share budget_usd=$usd_share $(date -Is)"
  attempted=$((attempted + 1))
  DESLOP_SOURCE=quality \
  DESLOP_REPO="$repo" \
  DESLOP_LANG="$language" \
  DESLOP_PROJECT_PATH=. \
  DESLOP_BRANCH_SLUG="$name" \
  DESLOP_STATE_DIR="$state_root/$name" \
  DESLOP_REQUIRE_MAIN_RULESET=1 \
  DESLOP_QUALITY_MAX_PRS=1 \
  DESLOP_QUALITY_BUDGET_S="$(( share > setup_s ? share - setup_s : share ))" \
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
