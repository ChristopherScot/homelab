# shellcheck shell=bash disable=SC2154
# The quality work source's steps, sourced by nightly-desloppify.sh when
# DESLOP_SOURCE=quality. Each function reads the runner's variables
# ($dir, $branch, $REPO, $INTEGRATION_BRANCH, $SOURCE_STATE, $HERE) and
# returns non-zero to stop the run.

QUALITY_PY="${DESLOPPIFY_VENV:-/opt/desloppify-venv}/bin/python"
QUALITY_CLI="$HERE/quality.py"

quality() { "$QUALITY_PY" "$QUALITY_CLI" "$@"; }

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

quality_prepare() {
  QUALITY_NIGHT="$SOURCE_STATE/$(date +%Y%m%d-%H%M)"
  mkdir -p "$QUALITY_NIGHT" || return 1
  QUALITY_LEDGER="$SOURCE_STATE/ledger.json"

  if ! (cd "$dir" && yarn install --immutable >/dev/null 2>&1); then
    echo "FATAL: yarn install --immutable failed on $branch"
    return 1
  fi

  quality refresh --repo "$REPO" --ledger "$QUALITY_LEDGER" \
    || echo "WARNING: could not refresh PR states; closed PRs are not yet marked rejected"

  quality detect --repo-dir "$dir" --raw-dir "$QUALITY_NIGHT/before" \
    --out "$QUALITY_NIGHT/findings.json" || return 1

  quality plan --findings "$QUALITY_NIGHT/findings.json" --ledger "$QUALITY_LEDGER" \
    --out "$QUALITY_NIGHT/task.json"
  local rc=$?
  [ "$rc" -eq 0 ] || return "$rc"

  QUALITY_TASK="$QUALITY_NIGHT/task.json"
  QUALITY_BASE=$(git -C "$dir" rev-parse HEAD) || return 1
  QUALITY_CATEGORY=$(jq -r '.category' "$QUALITY_TASK")
}

quality_discard() {
  git -C "$dir" reset --quiet --hard "$QUALITY_BASE"
  git -C "$dir" clean -qfd
}

quality_publish() {
  local report=$1 outcome head existing reason pr body subject
  outcome=$(jq -r '.outcome // "BLOCKED"' "$report" 2>/dev/null)
  head=$(git -C "$dir" rev-parse HEAD)

  jq -r --arg category "$QUALITY_CATEGORY" \
    '"quality_run outcome=\(.outcome // "BLOCKED") category=\($category) " +
     "stop_reason=\(.stop_reason // "unknown") cost_usd=\(.cost_usd // 0) " +
     "turns=\(.turns // 0) elapsed_s=\(.elapsed_s // 0) tools_denied=\(.tools_denied // 0) " +
     "branch=\(.branch)"' "$report" 2>/dev/null

  existing=$(gh pr list --repo "$REPO" --head "$branch" --state open \
               --json number --jq '.[0].number // empty' 2>/dev/null)
  if [ -n "$existing" ]; then
    echo "quality_policy_breach pr=$existing detail=\"a PR existed before the gate ran\""
  fi

  if [ "$head" = "$QUALITY_BASE" ]; then
    reason="no commit (agent outcome $outcome)"
    quality record --ledger "$QUALITY_LEDGER" --task "$QUALITY_TASK" --branch "$branch" \
      --outcome failed --reason "$reason"
    quality_discard
    echo "=== nightly quality complete (no PR: $reason) $(date -Is) ==="
    return 0
  fi

  if ! quality gate --repo-dir "$dir" --task "$QUALITY_TASK" \
         --before "$QUALITY_NIGHT/findings.json" --base "$QUALITY_BASE" \
         --raw-dir "$QUALITY_NIGHT/after" --out "$QUALITY_NIGHT/gate.json"; then
    reason=$(jq -r '.problems[0] // "gate failed"' "$QUALITY_NIGHT/gate.json" 2>/dev/null)
    quality record --ledger "$QUALITY_LEDGER" --task "$QUALITY_TASK" --branch "$branch" \
      --outcome failed --reason "${reason:-gate failed}"
    quality_discard
    echo "=== nightly quality complete (gate refused the change) $(date -Is) ==="
    return 0
  fi

  if ! submit_err=$( (cd "$dir" && gh stack submit) 2>&1 ); then
    echo "FATAL: gh stack submit failed after the gate passed"
    echo "$submit_err" | head -5
    return 1
  fi
  pr=$(gh pr list --repo "$REPO" --head "$branch" --state open \
         --json number --jq '.[0].number // empty' 2>/dev/null)
  if [ -z "$pr" ]; then
    echo "FATAL: submitted $branch but found no open PR for it"
    return 1
  fi

  subject=$(git -C "$dir" log -1 --format=%s)
  body=$(quality pr-body --task "$QUALITY_TASK" --gate "$QUALITY_NIGHT/gate.json" --report "$report")
  gh pr edit "$pr" --repo "$REPO" --title "quality($QUALITY_CATEGORY): $subject" --body "$body" \
    >/dev/null || echo "WARNING: could not set the title and body of #$pr"

  quality record --ledger "$QUALITY_LEDGER" --task "$QUALITY_TASK" --branch "$branch" \
    --outcome submitted --pr "$pr"
  echo "quality_pr pr=$pr category=$QUALITY_CATEGORY url=https://github.com/$REPO/pull/$pr"
  echo "=== nightly quality complete $(date -Is) ==="
}
