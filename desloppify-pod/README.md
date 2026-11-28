# desloppify pod

Runs [desloppify](https://github.com/peteromallet/desloppify) against
`projects/webapp` in `schoolhouse-world/app` and opens draft PRs in a stack
above the integration branch for human review.

## main is unreachable

Four independent layers, in the order they stop a mistake:

1. **Credential.** A fine-grained PAT scoped to this one repo with
   Contents + Pull requests write and no Administration scope, so branch
   protection cannot be removed. `nightly-desloppify.sh` refuses to start
   if the token can read main's protection, which an over-scoped token can.
2. **Tool policy** (`policy.py`), consulted from a `PreToolUse` hook before
   every tool call. Pushes to a protected branch, PRs based on anything but
   the integration branch, `gh pr merge`, and protection-API calls are all
   refused before they execute.
3. **Branch protection** on the integration branch.
4. **The prompt**, which is the weakest and is treated as such.

`can_use_tool` is deliberately not used: it is consulted only for calls the
CLI has not already auto-approved. Measured, five of five read-only
commands bypassed it while a `PreToolUse` hook saw every one.

## Layout

| File | What |
|---|---|
| `policy.py` | The allow/deny decision for every tool call |
| `test_policy.py` | 108 cases; `python3 test_policy.py` |
| `run.py` | One session: hook, structured report, budget cap |
| `nightly-desloppify.sh` | Branch setup, state symlink, PR verification, merge |

## State

desloppify's queue lives on the PVC at `$DESLOP_STATE_DIR/webapp` and is
symlinked into the clone as `.desloppify`, so work is incremental across
runs rather than restarting each night.

## Why webapp only

`app` is a yarn-workspaces monorepo with nine projects in `projects/`.
desloppify's docs are explicit that scanning a parent containing several
programs "mixes state and path context, producing unreliable results", so
the scan is scoped to the one project the repo's own lint scripts target.

## Merging

The agent cannot merge; `gh pr merge` is refused by policy. The runner leaves
the stack open as drafts for a human to review and merge.

## PR scorecards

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
