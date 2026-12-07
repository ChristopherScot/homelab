# shellcheck shell=bash disable=SC2154,SC2034
# The quality work source's steps, sourced by nightly-desloppify.sh when
# DESLOP_SOURCE=quality. Each function reads the runner's variables
# ($dir, $branch, $REPO, $PROJECT_PATH, $QUALITY_LANG, $BRANCH_SLUG, $BRANCH_PREFIX, $INTEGRATION_BRANCH,
# $SOURCE_STATE, $HERE) and returns non-zero to stop the run.
#
# A night is one unit: its task is gated and recorded, or it is thrown
# away. Nothing a night did reaches GitHub without passing the gate.

QUALITY_PY="${DESLOPPIFY_VENV:-/opt/desloppify-venv}/bin/python"
QUALITY_CLI="$HERE/quality.py"
QUALITY_LEDGER="$SOURCE_STATE/ledger.json"
QUALITY_PENDING="$SOURCE_STATE/pending-task.json"

quality() { "$QUALITY_PY" "$QUALITY_CLI" "$@"; }

quality_record() {
  local outcome=$1 reason=${2:-} task=${3:-$QUALITY_TASK} flag=${4:-}
  quality record --ledger "$QUALITY_LEDGER" --task "$task" --branch "$branch" \
    --outcome "$outcome" ${reason:+--reason "$reason"} $flag ${QUALITY_NIGHT_ID:+--tried-in "$QUALITY_NIGHT_ID"}
  [ "$outcome" = claimed ] || rm -f "$QUALITY_PENDING"
}

# The trunk mirrors main: nothing ever merges into it, so moving it is a
# fast-forward. The stack is then rebased onto it by `gh stack sync`, which
# is what keeps a month of stacked work applying to current main.
quality_sync_trunk() {
  local trunk_sha main_sha
  trunk_sha=$(git -C "$dir" rev-parse "origin/$INTEGRATION_BRANCH") || return 1
  main_sha=$(git -C "$dir" rev-parse origin/main) || return 1
  if [ "$trunk_sha" = "$main_sha" ]; then
    echo "trunk: $INTEGRATION_BRANCH already at main"
    return 0
  fi
  if ! git -C "$dir" merge-base --is-ancestor "$trunk_sha" "$main_sha"; then
    echo "quality_trunk_diverged detail=\"$INTEGRATION_BRANCH has commits main does not; not moving it\""
    return 0
  fi
  if git -C "$dir" push --quiet origin "$main_sha:refs/heads/$INTEGRATION_BRANCH"; then
    git -C "$dir" fetch --quiet origin || return 1
    echo "trunk: fast-forwarded $INTEGRATION_BRANCH to main ${main_sha:0:10}"
  else
    echo "quality_trunk_push_failed detail=\"could not fast-forward $INTEGRATION_BRANCH\""
  fi
}

# A resumed branch holds whatever an interrupted night left: possibly a
# commit the gate never saw. Reset it to its stack parent so tonight's gate
# sees everything that would be published, and record the lost night
# without charging its findings an attempt.
quality_reset_resumed() {
  local stack_json=$1 parent base own
  parent=$(printf '%s' "$stack_json" | jq -r '.branches | if length > 1 then .[-2].name else empty end' 2>/dev/null)
  base="${parent:-origin/$INTEGRATION_BRANCH}"
  own=$(git -C "$dir" rev-list --count "$base..HEAD" 2>/dev/null || echo 0)
  if [ -f "$QUALITY_PENDING" ]; then
    quality_record interrupted "run ended before its task was gated" "$QUALITY_PENDING"
  fi
  git -C "$dir" reset --quiet --hard "$base" || return 1
  git -C "$dir" clean -qfd
  echo "quality_resume_reset base=$base discarded_commits=$own"
}

quality_check_project() {
  [ "$QUALITY_LANG" = go ] || return 0
  local module=go.mod
  [ "$PROJECT_PATH" = . ] || module="${PROJECT_PATH%/}/go.mod"
  if ! git -C "$dir" rev-parse --verify --quiet origin/main >/dev/null; then
    echo "FATAL: $REPO has no origin/main"
    return 1
  fi
  if ! git -C "$dir" cat-file -e "origin/main:$module" 2>/dev/null; then
    echo "SKIP: $REPO has no $module on main; only a module at the project root is supported"
    return 78
  fi
}

quality_install_deps() {
  quality install --repo-dir "$dir" || { echo "FATAL: installing dependencies failed on $branch"; return 1; }
}

quality_prepare() {
  QUALITY_IDLE=""
  QUALITY_STOP=""
  refresh_github_token || return 1
  QUALITY_NIGHT="$SOURCE_STATE/$(date +%Y%m%d-%H%M%S)"
  mkdir -p "$QUALITY_NIGHT" || return 1

  quality_install_deps || return 1

  local broken
  if ! broken=$(quality base-check --repo-dir "$dir"); then
    QUALITY_STOP=$(printf '%s' "$broken" | tr '\n"' '  ' | cut -c1-400)
    return 0
  fi

  quality refresh --repo "$REPO" --branch-prefix "$BRANCH_PREFIX/" --ledger "$QUALITY_LEDGER" \
    || echo "WARNING: could not refresh PR states; rejections since the last run are not yet applied"

  quality detect --repo-dir "$dir" --project "$PROJECT_PATH" --lang "$QUALITY_LANG" \
    --raw-dir "$QUALITY_NIGHT/before" --out "$QUALITY_NIGHT/findings.json" || return 1

  git -C "$dir" fetch --quiet origin main \
    || echo "WARNING: could not fetch main; code it gained since the night began is not yet held back as recent"
  quality plan --findings "$QUALITY_NIGHT/findings.json" --ledger "$QUALITY_LEDGER" --lang "$QUALITY_LANG" \
    --repo-dir "$dir" --upstream origin/main \
    ${QUALITY_NIGHT_ID:+--skip-tried-in "$QUALITY_NIGHT_ID"} \
    --out "$QUALITY_NIGHT/task.json"
  case $? in
    0) ;;
    3) QUALITY_IDLE=1; return 0 ;;
    *) return 1 ;;
  esac

  QUALITY_TASK="$QUALITY_NIGHT/task.json"
  cp "$QUALITY_TASK" "$QUALITY_PENDING" || return 1
  QUALITY_BASE=$(git -C "$dir" rev-parse HEAD) || return 1
  export QUALITY_BASE
  QUALITY_CATEGORY=$(jq -r '.category' "$QUALITY_TASK")
  QUALITY_BASE_DIR=$(quality base-tree --repo-dir "$dir" --base "$QUALITY_BASE") || return 1
  export QUALITY_BASE_DIR
}

quality_discard() {
  git -C "$dir" reset --quiet --hard "$QUALITY_BASE"
  git -C "$dir" clean -qfd
  quality evidence-clear --repo-dir "$dir"
}

quality_upload_evidence() {
  local pr=$1 staging local_file name failed=0
  staging=$(mktemp -d)
  : > "$QUALITY_NIGHT/uploaded"
  if ! quality evidence-assets --gate "$QUALITY_NIGHT/gate.json" --pr "$pr" > "$staging/list"; then
    echo "WARNING: could not list the evidence images; the PR shows none"
    rm -rf "$staging"
    return 0
  fi
  while IFS=$(printf '\t') read -r local_file name; do
    [ -n "$name" ] || continue
    if cp "$local_file" "$staging/$name" \
        && gh release upload pr-assets "$staging/$name" --repo "$REPO" --clobber >/dev/null 2>&1; then
      echo "$name" >> "$QUALITY_NIGHT/uploaded"
    else
      failed=$((failed + 1))
    fi
  done < "$staging/list"
  rm -rf "$staging"
  [ "$failed" -eq 0 ] || echo "WARNING: $failed evidence image(s) could not be uploaded to pr-assets"
}

quality_open_pr() {
  gh pr list --repo "$REPO" --head "$branch" --state open \
    --json number --jq '.[0].number // empty' 2>/dev/null
}

quality_publish() {
  local report=$1 outcome stop head existing reason pr body subject rc
  QUALITY_PUBLISHED=0
  refresh_github_token || return 1
  outcome=$(jq -r '.outcome // "BLOCKED"' "$report" 2>/dev/null)
  stop=$(jq -r '.stop_reason // "unknown"' "$report" 2>/dev/null)
  head=$(git -C "$dir" rev-parse HEAD)

  jq -r --arg category "$QUALITY_CATEGORY" \
    '"quality_run outcome=\(.outcome // "BLOCKED") category=\($category) " +
     "stop_reason=\(.stop_reason // "unknown") cost_usd=\(.cost_usd // 0) " +
     "turns=\(.turns // 0) elapsed_s=\(.elapsed_s // 0) tools_denied=\(.tools_denied // 0) " +
     "branch=\(.branch)"' "$report" 2>/dev/null

  existing=$(quality_open_pr)
  if [ -n "$existing" ]; then
    echo "FATAL: PR #$existing exists for $branch before the gate ran; its content is ungated"
    quality_record interrupted "a PR existed before the gate ran"
    quality_discard
    return 1
  fi

  if [ "$head" = "$QUALITY_BASE" ]; then
    reason="no commit (agent outcome $outcome, stop $stop)"
    if [ "$stop" = completed ] && [ "$outcome" != PROGRESS ]; then
      quality_record failed "$reason"
    else
      quality_record interrupted "$reason"
    fi
    quality_discard
    echo "--- quality task done (no PR: $reason) $(date -Is)"
    return 0
  fi

  quality gate --repo-dir "$dir" --project "$PROJECT_PATH" --lang "$QUALITY_LANG" --task "$QUALITY_TASK" \
    --before "$QUALITY_NIGHT/findings.json" --base "$QUALITY_BASE" \
    --raw-dir "$QUALITY_NIGHT/after" --out "$QUALITY_NIGHT/gate.json" --report "$report" \
    --audit "$(audit_for "$report")" --preview "$(preview_for "$report")"
  rc=$?
  if [ "$rc" -ne 0 ]; then
    verdict=$(jq -r '.outcome // "failed"' "$QUALITY_NIGHT/gate.json" 2>/dev/null)
    reason=$(jq -r '.reason // "gate failed"' "$QUALITY_NIGHT/gate.json" 2>/dev/null)
    case "${verdict:-failed}" in
      interrupted) quality_record interrupted "${reason:-gate could not run}" "$QUALITY_TASK" --inconclusive ;;
      unproven) quality_record unproven "${reason:-the agent did not prove its change}" ;;
      *) quality_record failed "${reason:-gate failed}" ;;
    esac
    quality_discard
    echo "--- quality task done (gate refused the change) $(date -Is)"
    return 0
  fi

  refresh_github_token || return 1
  quality_record claimed
  if ! submit_err=$( (cd "$dir" && gh stack submit) 2>&1 ); then
    echo "FATAL: gh stack submit failed after the gate passed"
    echo "$submit_err" | head -5
    return 1
  fi
  pr=$(quality_open_pr)
  if [ -z "$pr" ]; then
    echo "FATAL: submitted $branch but found no open PR for it; the next refresh reconciles by branch"
    return 1
  fi
  rm -f "$QUALITY_PENDING"

  quality_upload_evidence "$pr"
  subject=$(git -C "$dir" log -1 --format=%s)
  body=$(quality pr-body --task "$QUALITY_TASK" --gate "$QUALITY_NIGHT/gate.json" \
           --trunk "$INTEGRATION_BRANCH" \
           --before-raw "$QUALITY_NIGHT/before" --after-raw "$QUALITY_NIGHT/after" --lang "$QUALITY_LANG" \
           --pr "$pr" --repo "$REPO" --uploaded "$QUALITY_NIGHT/uploaded")
  gh pr edit "$pr" --repo "$REPO" --title "quality($QUALITY_CATEGORY): $subject" --body "$body" \
    >/dev/null || echo "WARNING: could not set the title and body of #$pr"

  echo "quality_pr pr=$pr category=$QUALITY_CATEGORY url=https://github.com/$REPO/pull/$pr"
  QUALITY_PUBLISHED=1
  echo "--- quality task done (PR #$pr) $(date -Is)"
}

quality_next_branch() {
  local next add_err
  next="$BRANCH_PREFIX/$BRANCH_SLUG-$(date +%Y%m%d-%H%M%S)"
  if ! add_err=$( (cd "$dir" && gh stack add "$next") 2>&1 ); then
    echo "FATAL: gh stack add $next failed"
    echo "$add_err" | head -5
    return 1
  fi
  branch="$next"
  echo "work branch: $branch (added to the stack for the next task)"
}

quality_night() {
  local published=0 attempted=0 started decision reports=() report_args publish_rc
  started=$(date +%s)
  QUALITY_NIGHT_ID="night-$started-$$"
  while :; do
    report_args=()
    for r in "${reports[@]}"; do report_args+=(--report "$r"); done
    decision=$(quality next --published "$published" --attempted "$attempted" \
      --max-prs "${DESLOP_QUALITY_MAX_PRS:-3}" --max-attempts "${DESLOP_QUALITY_MAX_ATTEMPTS:-8}" \
      --budget-usd "${DESLOP_QUALITY_BUDGET_USD:-100}" "${report_args[@]}")
    case "$decision" in
      "go "*) read -r _ QUALITY_AGENT_TIMEOUT QUALITY_AGENT_MAX_COST <<<"$decision" ;;
      *)
        echo "quality_night_stop published=$published attempted=$attempted elapsed_s=$(( $(date +%s) - started )) reason=\"${decision#stop }\""
        break ;;
    esac

    quality_prepare || return 1
    if [ -n "${QUALITY_STOP:-}" ]; then
      echo "quality_base_broken repo=$REPO reason=\"$QUALITY_STOP\""
      echo "quality_night_stop published=$published attempted=$attempted elapsed_s=$(( $(date +%s) - started )) reason=\"$QUALITY_STOP\""
      break
    fi
    if [ -n "$QUALITY_IDLE" ]; then
      echo "quality_night_stop published=$published attempted=$attempted elapsed_s=$(( $(date +%s) - started )) reason=\"nothing left to plan\""
      break
    fi
    report="$STATE_DIR/report-$(date +%Y%m%d-%H%M%S).json"
    reports+=("$report")
    task_args=(--task "$QUALITY_TASK")
    QUALITY_EVIDENCE_PREVIEW=$(preview_for "$report")
    export QUALITY_EVIDENCE_PREVIEW
    echo "quality_task n=$((attempted + 1)) category=$QUALITY_CATEGORY agent_timeout_s=$QUALITY_AGENT_TIMEOUT agent_max_usd=$QUALITY_AGENT_MAX_COST"
    run_agent
    echo "task run rc=${rc:-unknown} report=$report"
    quality_publish "$report"
    publish_rc=$?
    rm -rf "$QUALITY_EVIDENCE_PREVIEW" "$QUALITY_EVIDENCE_PREVIEW-agent"
    [ "$publish_rc" -eq 0 ] || return 1
    attempted=$((attempted + 1))
    if [ "$QUALITY_PUBLISHED" = 1 ]; then
      published=$((published + 1))
      if [ "$published" -lt "${DESLOP_QUALITY_MAX_PRS:-3}" ]; then
        quality_next_branch || return 1
      fi
    fi
  done
  echo "=== nightly quality complete (published $published PR(s) in $attempted task(s)) $(date -Is) ==="
}
