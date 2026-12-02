# quality-go pod

Runs the `quality` work source nightly against ChristopherScot's Go repos,
one draft PR at most per repo, each stacked on that repo's `quality-eval`
trunk. Nothing merges; the stacks are reviewed in a batch about once a month.

This directory is only the deployment. The runner, the agent harness and the
quality source live in `desloppify-pod/` and ship in the same image; the
multi-repo loop is `desloppify-pod/quality-repos.sh`. This pod has its own
StatefulSet, PVCs, clones, state, CronJob, KEDA window and secrets, separate
from the schoolhouse `quality` pod.

| | |
|---|---|
| Schedule | 07:00 America/New_York. KEDA wakes the pod at 06:55; the running job holds it until the night ends, and an idle pod is released after 11:15 |
| Repos | every non-archived, non-fork Go repo the `christopherscot-quality` GitHub App is installed on (ChristopherScot → All repositories) whose `main` has a ruleset requiring a PR, except `ChristopherScot/homelab`, which runs the cluster through GitOps and must never be changed by this pod. A night takes every one of them, or as many as its spend budget (`DESLOP_QUALITY_BUDGET_USD`) can give the least a task needs (`quality min-task-usd`), with one PR and at most `DESLOP_QUALITY_REPO_ATTEMPTS` tasks each; the window moves on through the sorted list each day |
| Guard | the broker lists and serves only repos whose `main` requires a PR; the runner checks again before starting |
| Credentials | the App's key (`kv/claude-pods/quality-go-app`, created by `bootstrap/github-app-setup.py`) is mounted only in the `github-token-broker` sidecar. The agent's container asks it, over `/run/github-broker/broker.sock`, for a one-hour token scoped to the repo being worked on; it refuses excluded repos and repos without a PR ruleset. Plus `quality-go-claude` |
| Modules | `GOPROXY` is the cluster's Athens cache |
| State | `/workspace/.quality-state/<repo>/` holds that repo's logs and reports; its ledger is in `quality-<repo>/` inside it |
| Reject a PR | add the `quality-rejected` label |

A night has no time budget: it ends when every repo has had its turn. The
CronJob's 23-hour `activeDeadlineSeconds` stops a night before the next one
is due; a long but healthy night can reach it too, and is then cut off
mid-task, which the next night resumes. Each night logs its length
(`quality_night_stop … elapsed_s=`). With no time budget, a night can
overlap the schoolhouse quality pod's; both pods request their
memory, so the scheduler places them only where they fit. Only one night runs on
a clone at a time: the runner holds a lock on its state directory.

Manifest tests are shared with desloppify-pod and run with
`POD=quality-go POD_DIR=quality-go-pod`.
