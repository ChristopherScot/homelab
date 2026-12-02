# desloppify pod

Runs nightly against `projects/webapp` in `schoolhouse-world/app` and opens
draft PRs as a gh-stack on an integration branch. Nothing merges: the stack
is reviewed in a batch about once a month. Each night builds on the last, so
a run sees the code as if earlier fixes had already landed.

This directory holds the runner and harness, and deploys the `desloppify`
source (currently paused). The `quality` source runs from the same image
in its own pod; see `quality-pod/`. `DESLOP_SOURCE` picks what a night
works on:

| Source | Trunk | Branches | What decides the work |
|---|---|---|---|
| `quality` (deployed by `quality-pod/`) | `quality-eval` | `quality/webapp-*` | Deterministic detectors, ranked by the runner |
| `desloppify` | `chris-agentic-looping` | `desloppify/webapp-*` | desloppify's own queue and LLM review |

## The quality source

The runner, not the agent, decides what is worth fixing:

1. **Trunk.** `quality-eval` mirrors main: it is fast-forwarded to
   `origin/main` each night and `gh stack sync` rebases the stack onto it,
   so a month of stacked work keeps applying to current main.
2. **Detect** (`quality.py detect`). fallow (dead code, import cycles,
   duplication, complexity hotspots), qlty smells (corroborates complexity)
   and zizmor (workflow hardening) run on the top of the stack. Raw output is
   kept per night under `$DESLOP_STATE_DIR/quality-webapp/<night>/`.
3. **Plan** (`quality.py plan`). One task per night: categories rotate
   least-recently-attempted first, and the batch is one coherent change (a
   directory's dead exports, one cycle, one duplicated block, one function).
   Findings already claimed by an open PR, rejected, or failed twice are
   skipped, per `ledger.json`.
4. **Fix.** The agent gets only that task and may not use `gh`. Its prompt
   lists the gate's rules, rendered from `gate.describe_rules`.
5. **Gate** (`quality.py gate`). Uncommitted leftovers are discarded so the
   committed change is what gets tested, and the detectors run again. The
   commit is refused if a targeted finding remains, an import it adds closes a
   new cycle (fallow names only some of the cycles in a tangle, so a fix can
   surface an old one), a complexity or duplication finding reappears in a file
   it touches, a suppression comment was added, comments exceed a quarter of
   the added lines, anything outside `projects/webapp` changed, lint fails, or
   a related test fails because of the change. A failing test is run again,
   and the failing test files are run on the base in a separate worktree (the
   clone's HEAD never moves, so a kill cannot strand it); only tests that fail
   both times with the change and pass on the base count against it.
   Otherwise the night is interrupted, with the vitest logs kept in its
   directory. A finding interrupted three times is parked.
6. **Publish.** Only a passing commit is submitted, by the runner. The claim
   is written to the ledger first, keyed by branch, and reconciled against
   GitHub by branch name on every run, so a kill between submitting and
   recording orphans nothing. The PR body lists only the checks that ran.

A night is one unit: gated and recorded, or thrown away. A refused change
costs its findings one of two attempts; a night that never reached a
verdict (rate limit, timeout, failed migration, kill) costs none. A resumed
branch is reset to its stack parent first, so work an interrupted night
committed can never reach a PR ungated.

**Scorecard.** Every PR body carries a table of whole-webapp metrics from
fallow (dead code, import cycles, duplication, complexity, maintainability)
and qlty (smells), before and after the change (`scorecard.py`). It reuses the
night's detection and the gate's re-run, so nothing extra is scanned and every
difference is the PR's own.

**A night** repeats plan, fix, gate and publish until it has published
`DESLOP_QUALITY_MAX_PRS` PRs (3), or reaches 8 attempts, or the
`DESLOP_QUALITY_BUDGET_USD` spend budget ($100; each task may spend what is
left, up to $50). Every task's agent gets the same two hours; there is no
time budget for the night. The CronJob's `activeDeadlineSeconds` (23 hours)
ends a night before the next one is due; a long but healthy night can reach
it too and is then cut off mid-task, which the next night resumes. Each night
logs its length (`quality_night_stop … elapsed_s=`). Only one night runs on a
clone at a time: the runner holds a lock on its state directory and a second
one exits with 75. Each task re-detects on top of the stack, so it sees the
night's earlier PRs as merged.

**Rejecting work:** add the `quality-rejected` label. That leaves the stack
intact, which closing a mid-stack PR does not. Closing still counts as a
rejection, for the month-end review. Either way the findings are never
attempted again.

`workflow-hardening` is detected but not planned: changing
`.github/workflows` needs the Workflows permission the PAT does not have.

## main is unreachable

1. **Credential.** A fine-grained PAT scoped to this one repo with
   Contents + Pull requests write and no Administration scope.
   `nightly-desloppify.sh` refuses to start if the token can read main's
   protection, which an over-scoped token can.
2. **Tool policy** (`policy.py`), consulted from a `PreToolUse` hook before
   every tool call. Pushes, PRs based on anything but the integration
   branch, `gh pr merge`, `gh stack submit --open` and protection-API calls
   are refused before they execute.
3. **The pre-push hook** the runner installs, which refuses protected
   branches for pushes the policy never sees.
4. **The prompt**, which is the weakest and is treated as such.

The integration branches are not protected.

`can_use_tool` is deliberately not used: it is consulted only for calls the
CLI has not already auto-approved. Measured, five of five read-only
commands bypassed it while a `PreToolUse` hook saw every one.

## Layout

| File | What |
|---|---|
| `nightly-desloppify.sh` | Branch and stack setup, the run, reporting |
| `run.py` | One agent session: hook, prompt per source, structured report |
| `policy.py` | The allow/deny decision for every tool call |
| `quality-steps.sh` | The quality source's trunk sync, prepare and publish steps |
| `quality.py` | detect / refresh / plan / gate / record / pr-body |
| `findings.py` | Detector output normalized into one shape |
| `ledger.py` | What has been claimed, rejected, merged or failed |
| `planner.py` | Category rotation and batching |
| `gate.py` | Diff and resolution checks |
| `fallowrc.json`, `qlty.toml` | Detector configs |

Tests: `python3 test_policy.py`, `test_quality.py`, `test_report.py`,
`test_timeout.py`, and the `test-*.sh` scripts.

## Why webapp only

`app` is a yarn-workspaces monorepo with nine projects in `projects/`, and
the scan is scoped to the one project the repo's own lint scripts target.

## PR scorecards

These scorecards apply only to `DESLOP_SOURCE=desloppify`; the `quality` source
uses its detector and gate reports and does not run Desloppify scoring.

Before the agent starts, the runner copies the TypeScript score state and config.
After the agent finishes (including account failover), `pr_scorecard.py` checks out
each PR's exact head SHA in a temporary detached worktree, installs that commit's
locked dependencies, and runs a full mechanical scan against its own copy of the
pre-session state. Each PR gets its own PNG and scan timestamp; later PRs' fixes
cannot raise an earlier PR's score. Subjective scores are inherited from the
pre-session review baseline, explicitly labelled rather than presented as a new
review. Detector coverage is shown beside the badge, with details in provenance.
The persistent queue, source checkout, and other PRs' evaluation state are untouched.

Images and a small provenance record live on the reserved `desloppify-scorecards`
branch in the same private repository. That branch contains only artifacts, is
outside the `desloppify/` work-branch namespace, and advances without force.
PR image links use the artifact commit SHA, so later runs cannot change them.
No source branch, stack relationship, or draft status is changed. Re-running
publication replaces the marked section and preserves the rest of the body.

The report's `scorecard` field and `desloppify_scorecard` log record show success,
skips, or failures, including partial publication. A publication failure makes
the nightly job fail without changing its code-work outcome or losing PR IDs.
The existing Contents and Pull requests write permissions cover publication.
Dependency installation and scanning each have a five-minute timeout within a
15-minute publication budget. Scan logs and the baseline stay beside the run
report; temporary worktrees are removed. No badge is published for a failed scan
or a PR whose head changes while it is evaluated.
Private-image rendering still needs a live check with an authenticated reviewer
when Desloppify is enabled again.
