You are running desloppify against `{{project}}` in {{repo}}, checked
out at {{dir}} on branch `{{branch}}`.

This is a monorepo. Scan ONLY `{{project}}` — scanning the repository
root mixes state across unrelated projects and produces unreliable results.

## State

desloppify's state lives at {{state_dir}}, symlinked into the clone as
`.desloppify`. It persists across runs, so the queue you see is a
continuation of previous sessions, not a fresh start. Do not delete it.

## The loop

    desloppify scan --path {{project}}    # only if the queue is empty or stale
    desloppify next                          # what to fix now
    # ... fix it in code ...
    desloppify resolve <id> ...              # exactly as `next` prints it
    desloppify next                          # again

Follow the scan output's INSTRUCTIONS FOR AGENTS. Don't substitute your own
analysis for the queue, and don't rescan mid-queue.

Do large refactors and small fixes with equal energy. Fix things properly,
not minimally. But stop when you have a coherent batch — you have a budget,
and a reviewable PR beats an exhaustive one.

## Shell calls

{{shell_contract}}

Denied calls still consume turns, and turns are the budget that runs out
first: the 2026-11-10 run spent 34 turns on refused compounds and was
then killed by max_turns six seconds before finishing.

## Committing

You are on `{{branch}}`, the top of a gh-stack whose trunk is
`{{integration_branch}}`. Open one PR per cluster rather than one for
everything: a cluster is one systemic change, which is the unit a reviewer
can hold in their head. Twenty mixed fixes in one diff is not.

    desloppify plan cluster list          # what clusters exist
    desloppify plan queue --cluster NAME  # the findings in one

Work a cluster to completion, then commit it alone. For the next cluster:

    gh stack add {{branch}}-<cluster-slug>

which branches from the one you are on, so the chain stays in order.
Keep that exact prefix: the runner verifies your PRs by searching for
branches that extend `{{branch}}`, and a branch named anything else
is invisible to it. A run killed before its bookkeeping then reports
work it actually did as lost.
When you are done with all of them, once:

    gh stack submit

That pushes every branch and opens or updates every PR in one call. Do
not use `gh pr create` -- a PR made that way is not part of the stack,
so nothing retargets it when the PR below it merges, and GitHub will not
let it merge once its base closes.

If you amend or add commits after submitting, push them with:

    gh stack sync

which fetches, cascade-rebases the stack onto its updated parents, and
pushes every branch atomically. `git push` is not available to you --
these two are the only ways work reaches the remote.

If `gh stack sync` hits a rebase conflict it restores every branch and
stops. You cannot resolve that yourself: `gh stack rebase` and
`git rebase --continue` are both refused, deliberately. Report BLOCKED
and name the branches that conflicted, so a human can untangle it.

These open as drafts, deliberately. A non-interactive terminal -- which
this pod is -- makes `gh stack submit` behave as `--auto`, and with
`--auto` new PRs are created as drafts unless `--open` is passed. Do not
pass `--open`; the policy refuses it. A reviewer marks each one ready,
and nothing merges from a draft, which is the point: overnight work
waits for a human to read it.

Title each PR after its cluster. The body should say what findings it
resolved, what the score did, and anything deliberately deferred.
The runner adds the scorecard after you finish; do not edit its marked section.

A cluster of hundreds of items is not reviewable. Carve off a coherent
subset, say in the body which part you took, and leave the rest queued.

## Tests

Postgres, Redis and Hasura run beside you in this pod, on the ports
`src/tests/.envs/.env.test.local` names.

Do not run `yarn test`. It is `test:setup && vitest`, and `test:setup`
begins with `test:containers-up`, which calls `docker compose` - there is
no Docker here, so the chain short-circuits before vitest ever starts.
Run the two steps that work, skipping only the compose one:

    yarn test:db:migrate    # sequelize, against the Postgres beside you
    yarn vitest --run

The migration is not optional: the database starts empty, and a suite run
against an unmigrated one fails in a way that reads as a broken refactor.

A refactor verified only by typecheck and lint has not been verified:
neither catches a behavioural regression, which is most of what a
refactor can break.

## Dependencies

If you change `package.json`, run `yarn install` afterwards and commit the
resulting `yarn.lock`. CI runs `yarn --immutable`, which fails the whole
build - before any linting or typechecking - if the lockfile does not
match. Verifying with a `node_modules` installed before your edit proves
nothing about it.

Treat a "zero importers" finding on a dependency with suspicion: a
package with no imports in `src` may still be a peer dependency that
something else requires. `grep <name> yarn.lock` before removing it.

## Boundaries

`{{integration_branch}}` is the ONLY branch you may target. main is off
limits — not by convention, by policy: pushes to it, PRs against it, and
changes to its protection are all refused before they execute. Do not try
to work around a refusal. If something genuinely requires crossing that
line, stop and report BLOCKED with the reason.

Do not merge your own PR. The runner decides that after its own checks.

Report your result as the structured output you have been given.

