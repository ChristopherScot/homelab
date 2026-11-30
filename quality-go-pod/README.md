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
| Status | the CronJob ships `suspend: true` until a GitHub credential exists; unsuspend it in `quality-go-cronjob.yaml` |
| Schedule | 07:00 America/New_York (KEDA wakes the pod at 06:55, releases it at 11:15) |
| Repos | every non-archived, non-fork Go repo the `christopherscot-quality` GitHub App is installed on (ChristopherScot → All repositories) whose `main` has a ruleset requiring a PR, except `ChristopherScot/homelab`, which runs the cluster through GitOps and must never be changed by this pod. A night takes as many repos as fit 20 minutes each in its 3.5 h, and the window moves on daily |
| Guard | the broker lists and serves only repos whose `main` requires a PR; the runner checks again before starting |
| Credentials | the App's key (`kv/claude-pods/quality-go-app`, created by `bootstrap/github-app-setup.py`) is mounted only in the `github-token-broker` sidecar. The agent's container asks it, over `/run/github-broker/broker.sock`, for a one-hour token scoped to the repo being worked on; it refuses excluded repos and repos without a PR ruleset. Plus `quality-go-claude` |
| Modules | `GOPROXY` is the cluster's Athens cache |
| State | `/workspace/.quality-state/<repo>/` holds that repo's logs and reports; its ledger is in `quality-<repo>/` inside it |
| Reject a PR | add the `quality-rejected` label |

The window starts after the schoolhouse quality pod's ends at 06:30, so the
two never hold memory at the same time.

Manifest tests are shared with desloppify-pod and run with
`POD=quality-go POD_DIR=quality-go-pod`.
